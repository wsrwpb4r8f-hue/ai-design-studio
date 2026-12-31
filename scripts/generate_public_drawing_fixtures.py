#!/usr/bin/env python3
"""Deterministic public-drawing fixtures for the "drawing -> PartSpec" VLM eval.

Generates, from the PUBLIC 10 reference parts (``tests/parts/P01.json`` ..
``P10.json``; zero private data, zero LLM/VLM calls, zero network):

  * 10 orthographic dimensioned engineering-drawing PNGs
    (``pub-dwg-01.png`` .. ``pub-dwg-10.png``, 1600x1100 RGB) drawn with
    Pillow (already present in the repo ``.venv``; no new dependency);
  * ``manifest_public_images.json`` — the image_id list handed to the VLM side.
    **Deliberately contains NO ground-truth dimension values, labels, counts or
    part codes** (only image ids, file names, view type, pixel size, byte size
    and SHA-256).  It can be sent as-is to the reviewer for the Gemini run;
  * ``ground_truth_dims.json`` — the scoring-side annotation table (dimension
    label, value in mm, how it is printed on the drawing, view, criticality and
    label aliases).  **Keep this file on the scoring side only.**

Rendering is deterministic: the same repository state produces byte-identical
PNGs / JSON (no timestamps, sorted keys, fixed font files shipped with
matplotlib's DejaVu fonts which already exist in the environment).

Usage::

    .venv/bin/python scripts/generate_public_drawing_fixtures.py \
        --out /workspace/downloads/public-drawing-fixtures-2026-12-31 \
        --verify

IMPORTANT: these fixtures are a deterministic evaluation harness input, NOT a
VLM benchmark score.  Running the scorer on them is a separate, explicitly
recorded step (see ``eval/drawing_vlm_eval.py``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from PIL import Image, ImageDraw, ImageFont  # noqa: E402

PARTS_DIR = REPO_ROOT / "tests" / "parts"
DEFAULT_OUT = Path("/workspace/downloads/public-drawing-fixtures-2026-12-31")

CANVAS_W = 1600
CANVAS_H = 1100
MANIFEST_SCHEMA = "ais-public-drawing-manifest-v1"
GROUND_TRUTH_SCHEMA = "ais-public-drawing-ground-truth-v1"
#: VLMImage.view_type enum value used in the manifest so a caller can build a
#: ``VLMImage(..., view_type=entry["view_type"])`` directly without translation.
VIEW_TYPE = "dimensioned_photo"
#: Descriptive drawing style tag (not the VLM enum).
DRAWING_KIND = "engineering_drawing"

IMAGE_IDS = [f"pub-dwg-{i:02d}" for i in range(1, 11)]
PART_IDS = [f"P{i:02d}" for i in range(1, 11)]

BLACK = (0, 0, 0)
GRAY = (110, 110, 110)
LIGHT = (170, 170, 170)


# ---------------------------------------------------------------------------
# Fonts (DejaVu ships with matplotlib, already installed in .venv)
# ---------------------------------------------------------------------------
def _font_path(bold: bool) -> str | None:
    names = ("DejaVuSans-Bold.ttf", "DejaVuSans.ttf") if bold else ("DejaVuSans.ttf",)
    candidates: list[Path] = []
    try:  # pragma: no cover - depends on matplotlib location
        import matplotlib

        base = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
        candidates.extend(base / n for n in names)
    except Exception:
        pass
    for root in (
        Path("/usr/share/fonts/truetype/dejavu"),
        Path("/usr/share/fonts/dejavu"),
        Path("/usr/local/share/fonts"),
    ):
        candidates.extend(root / n for n in names)
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return None


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = _font_path(bold)
    if path:
        return ImageFont.truetype(path, size=size)
    try:
        return ImageFont.load_default(size=size)  # Pillow >= 10.1
    except TypeError:  # pragma: no cover - very old Pillow
        return ImageFont.load_default()


# ---------------------------------------------------------------------------
# Drawing canvas primitives
# ---------------------------------------------------------------------------
class Canvas:
    def __init__(self, drawing_no: int, part_type: str):
        self.img = Image.new("RGB", (CANVAS_W, CANVAS_H), "white")
        self.d = ImageDraw.Draw(self.img)
        self.drawing_no = drawing_no
        self.part_type = part_type
        self.font_dim = _load_font(34, bold=True)
        self.font_small = _load_font(22)
        self.font_view = _load_font(22, bold=True)
        self.font_title = _load_font(26, bold=True)
        self._box(1180, 900, 1560, 1060)
        self._title_block()

    # -- basic shapes -----------------------------------------------------
    def line(self, p1: tuple[float, float], p2: tuple[float, float], width: int = 2, fill=BLACK) -> None:
        self.d.line([tuple(p1), tuple(p2)], fill=fill, width=width)

    def dashed(self, p1, p2, dash: int = 14, gap: int = 10, width: int = 2, fill=GRAY) -> None:
        import math

        x1, y1 = p1
        x2, y2 = p2
        total = math.hypot(x2 - x1, y2 - y1)
        if total <= 0:
            return
        ux, uy = (x2 - x1) / total, (y2 - y1) / total
        pos = 0.0
        while pos < total:
            end = min(pos + dash, total)
            self.line((x1 + ux * pos, y1 + uy * pos), (x1 + ux * end, y1 + uy * end), width, fill)
            pos += dash + gap

    def _box(self, x0, y0, x1, y1, width: int = 3, fill=None) -> None:
        self.d.rectangle([x0, y0, x1, y1], outline=BLACK, width=width, fill=fill)

    def rect(self, x0, y0, x1, y1, width: int = 4, fill=None) -> None:
        self.d.rectangle([min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)], outline=BLACK, width=width, fill=fill)

    def circle(self, cx, cy, r, width: int = 4, fill=None) -> None:
        self.d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=BLACK, width=width, fill=fill)

    def rounded_rect(self, x0, y0, x1, y1, radius, width: int = 4) -> None:
        self.d.rounded_rectangle([x0, y0, x1, y1], radius=radius, outline=BLACK, width=width)

    # -- text with white knockout -----------------------------------------
    def text(self, x, y, s: str, font=None, anchor: str = "mm", fill=BLACK) -> None:
        self.d.text((x, y), s, font=font or self.font_dim, fill=fill, anchor=anchor)

    def label(self, x, y, s: str, font=None, anchor: str = "mm") -> None:
        font = font or self.font_dim
        bbox = self.d.textbbox((x, y), s, font=font, anchor=anchor)
        pad = 5
        self.d.rectangle([bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad], fill="white")
        self.d.text((x, y), s, font=font, fill=BLACK, anchor=anchor)

    # -- arrow + dimensions ------------------------------------------------
    def arrow(self, tip, tail, size: int = 16, fill=BLACK) -> None:
        import math

        ang = math.atan2(tip[1] - tail[1], tip[0] - tail[0])
        a1 = ang + math.radians(22)
        a2 = ang - math.radians(22)
        p1 = (tip[0] - size * math.cos(a1), tip[1] - size * math.sin(a1))
        p2 = (tip[0] - size * math.cos(a2), tip[1] - size * math.sin(a2))
        self.d.polygon([tuple(tip), p1, p2], fill=fill)

    def dim_h(self, x1, x2, y, text, ext_y=None, gap: int = 10) -> None:
        if ext_y is not None:
            end_y = y - gap if y < ext_y else y + gap
            self.line((x1, ext_y), (x1, end_y), 2, GRAY)
            self.line((x2, ext_y), (x2, end_y), 2, GRAY)
        self.line((x1, y), (x2, y), 2, BLACK)
        self.arrow((x1, y), (x1 + 34, y))
        self.arrow((x2, y), (x2 - 34, y))
        self.label((x1 + x2) / 2, y - 27, str(text), self.font_dim)

    def dim_v(self, y1, y2, x, text, ext_x=None, side: str = "left", gap: int = 10) -> None:
        if ext_x is not None:
            end_x = x + gap if x > ext_x else x - gap
            self.line((ext_x, y1), (end_x, y1), 2, GRAY)
            self.line((ext_x, y2), (end_x, y2), 2, GRAY)
        self.line((x, y1), (x, y2), 2, BLACK)
        self.arrow((x, y1), (x, y1 + 34))
        self.arrow((x, y2), (x, y2 - 34))
        mid_y = (y1 + y2) / 2
        if side == "left":
            self.label(x - 14, mid_y, str(text), self.font_dim, anchor="rm")
        else:
            self.label(x + 14, mid_y, str(text), self.font_dim, anchor="lm")

    def leader(self, px, py, tx, ty, text, anchor: str = "lm") -> None:
        self.line((px, py), (tx, ty), 2, BLACK)
        self.arrow((px, py), (tx, ty))
        if anchor == "lm":
            self.label(tx + 6, ty, str(text), self.font_dim, anchor="lm")
        elif anchor == "rm":
            self.label(tx - 6, ty, str(text), self.font_dim, anchor="rm")
        elif anchor == "mm":
            self.label(tx, ty - 26, str(text), self.font_dim, anchor="mm")
        else:
            self.label(tx, ty, str(text), self.font_dim, anchor=anchor)

    def view_label(self, x, y, text: str) -> None:
        self.text(x, y, text, self.font_view, anchor="mm", fill=BLACK)

    # -- title block -------------------------------------------------------
    def _title_block(self) -> None:
        x0, y0, x1, y1 = 1180, 900, 1560, 1060
        self._box(x0, y0, x1, y1, width=3)
        for yy in (940, 985, 1025):
            self.line((x0, yy), (x1, yy), 2)
        self.text(x0 + 14, y0 + 20, f"PUBLIC DRAWING #{self.drawing_no:02d}", self.font_title, anchor="lm")
        self.text(x0 + 14, 962, f"PART TYPE: {self.part_type}", self.font_small, anchor="lm")
        self.text(x0 + 14, 1005, "UNIT: mm   ORTHOGRAPHIC", self.font_small, anchor="lm")
        self.text(x0 + 14, 1042, "DIMENSIONS ARE NOMINAL", self.font_small, anchor="lm")
        self.text(70, 1066, "ALL DIMENSIONS IN MILLIMETRES (mm)", self.font_small, anchor="lm")

    def save(self, path: Path) -> None:
        self.img.save(path, format="PNG", optimize=False)


# ---------------------------------------------------------------------------
# Annotation helpers
# ---------------------------------------------------------------------------
def _param(spec: dict[str, Any], name: str) -> float:
    for p in spec["parameters"]:
        if p["name"] == name:
            return float(p["value"])
    raise KeyError(f"{name} not in spec parameters")


def _ann(
    label: str,
    value: float,
    display: str,
    view: str,
    *,
    critical: bool = True,
    aliases: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "label": label,
        "display": display,
        "value_mm": float(value),
        "unit": "mm",
        "critical": bool(critical),
        "view": view,
        "aliases": list(aliases),
    }


# ---------------------------------------------------------------------------
# Per-part orthographic layouts (P01..P10) — deterministic drawings driven by
# the public PartSpec JSON files.  Every dimension printed on the drawing is
# recorded in the returned annotation list (ground truth).
# ---------------------------------------------------------------------------
LayoutFn = Callable[[Canvas, dict[str, Any]], list[dict[str, Any]]]


def layout_p01(c: Canvas, spec: dict[str, Any]) -> list[dict[str, Any]]:
    L, W, T = _param(spec, "length"), _param(spec, "width"), _param(spec, "thickness")
    d, inset, r = _param(spec, "hole_d"), _param(spec, "hole_inset"), _param(spec, "corner_r")
    s = 8.0
    x0, y0 = 150.0, 120.0
    x1, y1 = x0 + L * s, y0 + W * s
    c.rounded_rect(x0, y0, x1, y1, r * s, width=4)
    holes = [(inset, inset), (L - inset, inset), (inset, W - inset), (L - inset, W - inset)]
    for hx, hy in holes:
        cx, cy = x0 + hx * s, y0 + hy * s
        c.circle(cx, cy, d / 2 * s, width=4)
        c.dashed((cx - 26, cy), (cx + 26, cy), dash=8, gap=6, width=1, fill=LIGHT)
        c.dashed((cx, cy - 26), (cx, cy + 26), dash=8, gap=6, width=1, fill=LIGHT)
    c.dim_h(x0, x1, y0 - 62, f"{L:g}", ext_y=y0)
    c.dim_v(y0, y1, x0 - 70, f"{W:g}", ext_x=x0, side="left")
    c.dim_h(x0, x0 + inset * s, y1 + 62, f"{inset:g}", ext_y=y1)
    c.leader(x0 + (L - inset) * s, y0 + inset * s, x1 + 80, y0 + 40, f"4×Ø{d:g}")
    c.leader(x1 - r * s * 0.35, y1 - r * s * 0.35, x1 + 80, y1 - 20, f"R{r:g}")
    c.view_label((x0 + x1) / 2, y1 + 120, "TOP VIEW")
    fy0 = y1 + 180
    fy1 = fy0 + T * s
    c.rect(x0, fy0, x1, fy1, width=4)
    c.dim_v(fy0, fy1, x1 + 70, f"{T:g}", ext_x=x1, side="right")
    c.view_label((x0 + x1) / 2, fy1 + 56, "FRONT VIEW (THICKNESS)")
    return [
        _ann("length", L, f"{L:g}", "top", aliases=("板长", "板长 x", "长度", "长", "l", "overall length", "length_x")),
        _ann("width", W, f"{W:g}", "top", aliases=("板宽", "板宽 y", "宽度", "宽", "w", "overall width", "width_y")),
        _ann("thickness", T, f"{T:g}", "front", aliases=("板厚", "厚度", "厚", "t", "thk", "thickness_z")),
        _ann("hole_d", d, f"4×Ø{d:g}", "top", aliases=("孔径", "通孔直径", "孔直径", "hole diameter", "hole_dia", "d")),
        _ann("hole_inset", inset, f"{inset:g}", "top", aliases=("孔边距", "孔中心距", "inset", "edge distance", "边距")),
        _ann("corner_r", r, f"R{r:g}", "top", critical=False, aliases=("圆角", "圆角半径", "corner radius", "fillet", "fillet_r")),
    ]


def layout_p02(c: Canvas, spec: dict[str, Any]) -> list[dict[str, Any]]:
    L = _param(spec, "length")
    BW = _param(spec, "base_width")
    BT = _param(spec, "base_thickness")
    H = _param(spec, "total_height")
    PT = _param(spec, "plate_thickness")
    d = _param(spec, "hole_d")
    x1p, x2p = _param(spec, "hole_x1"), _param(spec, "hole_x2")
    yp, uz = _param(spec, "hole_y"), _param(spec, "upper_hole_z")
    s = 5.5
    x0, y0 = 170.0, 100.0
    x1, y1 = x0 + L * s, y0 + BW * s
    # top view: base 80x50 with 2 holes at (20,25) and (60,25); part y=0 is the bottom pixel edge
    c.rect(x0, y0, x1, y1, width=4)
    for hx in (x1p, x2p):
        cx, cy = x0 + hx * s, y1 - yp * s
        c.circle(cx, cy, d / 2 * s, width=4)
        c.dashed((cx - 22, cy), (cx + 22, cy), dash=8, gap=6, width=1, fill=LIGHT)
        c.dashed((cx, cy - 22), (cx, cy + 22), dash=8, gap=6, width=1, fill=LIGHT)
    c.dim_h(x0, x1, y0 - 58, f"{L:g}", ext_y=y0)
    c.dim_v(y0, y1, x0 - 66, f"{BW:g}", ext_x=x0, side="left")
    c.dim_h(x0, x0 + x1p * s, y1 + 58, f"{x1p:g}", ext_y=y1)
    c.dim_h(x0, x0 + x2p * s, y1 + 112, f"{x2p:g}", ext_y=y1)
    c.dim_v(y1 - yp * s, y1, x1 + 66, f"{yp:g}", ext_x=x1, side="right")
    c.leader(x0 + x2p * s, y1 - yp * s, x1 + 80, y0 + 30, f"4×Ø{d:g}")
    c.view_label((x0 + x1) / 2, y1 + 165, "TOP VIEW")
    # side view (looking along X): L-shape, base y 0..50 z 0..8, plate y 0..8 z 0..60
    sy_bottom = 980.0
    sx0 = x0
    sx1 = sx0 + BW * s
    base_top = sy_bottom - BT * s
    plate_right = sx0 + PT * s
    top_y = sy_bottom - H * s
    c.rect(sx0, base_top, sx1, sy_bottom, width=4)
    c.rect(sx0, top_y, plate_right, sy_bottom, width=4)
    # vertical plate hole (axis y) visible in side view as a circle at z = upper_hole_z
    hcy = sy_bottom - uz * s
    hcx = sx0 + PT / 2 * s
    c.circle(hcx, hcy, d / 2 * s, width=4)
    c.dashed((hcx - 20, hcy), (hcx + 20, hcy), dash=7, gap=5, width=1, fill=LIGHT)
    c.dashed((hcx, hcy - 20), (hcx, hcy + 20), dash=7, gap=5, width=1, fill=LIGHT)
    c.dim_v(hcy, sy_bottom, sx1 + 66, f"{uz:g}", ext_x=sx1, side="left")
    c.dim_v(top_y, sy_bottom, sx1 + 122, f"{H:g}", ext_x=sx1, side="right")
    c.dim_v(base_top, sy_bottom, sx0 - 66, f"{BT:g}", ext_x=sx0, side="left")
    c.dim_h(sx0, plate_right, top_y - 54, f"{PT:g}", ext_y=top_y)
    c.view_label(sx1 + 20, sy_bottom + 46, "SIDE VIEW")
    return [
        _ann("length", L, f"{L:g}", "top", aliases=("底板长", "长", "length_x", "底板长度")),
        _ann("base_width", BW, f"{BW:g}", "top", aliases=("底板宽", "宽", "base width", "width")),
        _ann("base_thickness", BT, f"{BT:g}", "side", aliases=("底板厚度", "底板厚", "base thickness", "thickness")),
        _ann("total_height", H, f"{H:g}", "side", aliases=("总高", "总高度", "total height", "height", "overall height")),
        _ann("plate_thickness", PT, f"{PT:g}", "side", aliases=("竖板厚度", "竖板厚", "plate thickness", "板厚")),
        _ann("hole_d", d, f"4×Ø{d:g}", "top", aliases=("孔径", "通孔直径", "孔直径", "hole diameter", "hole_dia")),
        _ann("hole_x1", x1p, f"{x1p:g}", "top", aliases=("第一列孔 x", "孔1 x", "hole 1 x", "first hole x", "x1")),
        _ann("hole_x2", x2p, f"{x2p:g}", "top", aliases=("第二列孔 x", "孔2 x", "hole 2 x", "second hole x", "x2")),
        _ann("hole_y", yp, f"{yp:g}", "top", aliases=("底板孔 y", "孔 y", "hole y", "base hole y", "y1")),
        _ann("upper_hole_z", uz, f"{uz:g}", "side", aliases=("竖板孔高度", "竖板孔 z", "upper hole z", "hole z", "z1")),
    ]


def layout_p03(c: Canvas, spec: dict[str, Any]) -> list[dict[str, Any]]:
    D = _param(spec, "outer_d")
    T = _param(spec, "thickness")
    B = _param(spec, "bore_d")
    bd = _param(spec, "bolt_d")
    pcd = _param(spec, "bolt_pcd")
    s = 5.0
    cx, cy = 560.0, 470.0
    R = D / 2 * s
    c.circle(cx, cy, R, width=4)
    c.circle(cx, cy, B / 2 * s, width=4)
    c.dashed((cx - R - 24, cy), (cx + R + 24, cy), width=2, fill=GRAY)
    c.dashed((cx, cy - R - 24), (cx, cy + R + 24), width=2, fill=GRAY)
    # bolt circle (dashed) + 6 bolt holes starting at 0°
    import math

    # dashed circle: draw as short arcs
    steps = 72
    for i in range(0, steps, 2):
        a0 = math.radians(360.0 * i / steps)
        a1 = math.radians(360.0 * (i + 1) / steps)
        c.line(
            (cx + pcd / 2 * s * math.cos(a0), cy - pcd / 2 * s * math.sin(a0)),
            (cx + pcd / 2 * s * math.cos(a1), cy - pcd / 2 * s * math.sin(a1)),
            2,
            GRAY,
        )
    for i in range(6):
        a = math.radians(360.0 * i / 6)
        bx = cx + pcd / 2 * s * math.cos(a)
        by = cy - pcd / 2 * s * math.sin(a)
        c.circle(bx, by, bd / 2 * s, width=4)
    # leaders
    c.leader(cx + R * math.cos(math.radians(45)), cy - R * math.sin(math.radians(45)), 930, 170, f"Ø{D:g}")
    c.leader(cx - (B / 2 * s) * math.cos(math.radians(45)), cy + (B / 2 * s) * math.sin(math.radians(45)), 215, 700, f"Ø{B:g}", anchor="lm")
    a = math.radians(60)
    bx, by = cx + pcd / 2 * s * math.cos(a), cy - pcd / 2 * s * math.sin(a)
    c.leader(bx + bd / 2 * s * 0.7, by - bd / 2 * s * 0.7, 930, 290, f"6×Ø{bd:g}")
    a = math.radians(200)
    px, py = cx + pcd / 2 * s * math.cos(a), cy - pcd / 2 * s * math.sin(a)
    c.leader(px, py, 250, 905, f"PCD Ø{pcd:g}")
    c.view_label(cx, cy + R + 40, "TOP VIEW")
    # side (thickness) view
    sy0 = 960.0
    sx0 = cx - R
    c.rect(sx0, sy0, sx0 + 2 * R, sy0 + T * s, width=4)
    c.dim_v(sy0, sy0 + T * s, sx0 + 2 * R + 70, f"{T:g}", ext_x=sx0 + 2 * R, side="right")
    c.view_label(sx0 + 2 * R, sy0 + T * s + 42, "SIDE VIEW")
    return [
        _ann("outer_d", D, f"Ø{D:g}", "top", aliases=("外径", "法兰外径", "outer diameter", "od", "diameter")),
        _ann("thickness", T, f"{T:g}", "side", aliases=("厚度", "法兰厚度", "厚", "thk", "t")),
        _ann("bore_d", B, f"Ø{B:g}", "top", aliases=("中心通孔", "中心孔", "内孔", "孔径", "bore", "bore diameter")),
        _ann("bolt_d", bd, f"6×Ø{bd:g}", "top", aliases=("螺栓孔", "螺栓孔直径", "bolt hole", "hole diameter", "bolt_d")),
        _ann("bolt_pcd", pcd, f"PCD Ø{pcd:g}", "top", aliases=("分度圆", "分度圆直径", "pcd", "pitch circle", "bolt circle", "bolt_pcd")),
    ]


def layout_p04(c: Canvas, spec: dict[str, Any]) -> list[dict[str, Any]]:
    L, W, H = _param(spec, "length"), _param(spec, "width"), _param(spec, "height")
    T = _param(spec, "wall_thickness")
    d, inset = _param(spec, "hole_d"), _param(spec, "hole_inset")
    s = 5.0
    x0, y0 = 150.0, 130.0
    x1, y1 = x0 + L * s, y0 + W * s
    c.rect(x0, y0, x1, y1, width=4)
    # inner cavity edge (open top shell) shown as a second rectangle inset by wall
    c.rect(x0 + T * s, y0 + T * s, x1 - T * s, y1 - T * s, width=2)
    for hx, hy in ((inset, inset), (L - inset, inset), (inset, W - inset), (L - inset, W - inset)):
        cx, cy = x0 + hx * s, y0 + hy * s
        c.circle(cx, cy, d / 2 * s, width=4)
        c.dashed((cx - 18, cy), (cx + 18, cy), dash=7, gap=5, width=1, fill=LIGHT)
        c.dashed((cx, cy - 18), (cx, cy + 18), dash=7, gap=5, width=1, fill=LIGHT)
    c.dim_h(x0, x1, y0 - 58, f"{L:g}", ext_y=y0)
    c.dim_v(y0, y1, x0 - 66, f"{W:g}", ext_x=x0, side="left")
    c.dim_h(x0, x0 + inset * s, y1 + 58, f"{inset:g}", ext_y=y1)
    c.leader(x0 + (L - inset) * s, y0 + inset * s, x1 + 70, y0 + 40, f"4×Ø{d:g}")
    c.view_label((x0 + x1) / 2, y1 + 100, "TOP VIEW")
    # front section (open top): U-shaped shell
    fy0 = y1 + 160
    fy1 = fy0 + H * s
    c.rect(x0, fy0, x1, fy1, width=4)
    c.line((x0, fy0), (x0 + T * s, fy0), 4)
    c.line((x1 - T * s, fy0), (x1, fy0), 4)
    c.line((x0 + T * s, fy0), (x0 + T * s, fy1 - T * s), 4)
    c.line((x1 - T * s, fy0), (x1 - T * s, fy1 - T * s), 4)
    c.line((x0 + T * s, fy1 - T * s), (x1 - T * s, fy1 - T * s), 4)
    c.dim_v(fy0, fy1, x1 + 70, f"{H:g}", ext_x=x1, side="right")
    c.leader(x0 + T * s / 2, (fy0 + fy1) / 2, x0 - 60, (fy0 + fy1) / 2 - 110, f"{T:g}", anchor="rm")
    c.view_label((x0 + x1) / 2, fy1 + 44, "FRONT SECTION VIEW")
    return [
        _ann("length", L, f"{L:g}", "top", aliases=("外形长", "长", "长度", "length_x", "x")),
        _ann("width", W, f"{W:g}", "top", aliases=("外形宽", "宽", "宽度", "width_y", "y")),
        _ann("height", H, f"{H:g}", "front", aliases=("外形高", "高", "高度", "总高", "z")),
        _ann("wall_thickness", T, f"{T:g}", "front", aliases=("壁厚", "侧壁厚", "壳体壁厚", "wall", "wall thickness", "t")),
        _ann("hole_d", d, f"4×Ø{d:g}", "top", aliases=("孔径", "底孔直径", "通孔直径", "hole diameter", "hole_dia")),
        _ann("hole_inset", inset, f"{inset:g}", "top", aliases=("孔边距", "孔中心距", "inset", "edge distance")),
    ]


def layout_p05(c: Canvas, spec: dict[str, Any]) -> list[dict[str, Any]]:
    TL = _param(spec, "total_length")
    MD = _param(spec, "middle_d")
    ML = _param(spec, "middle_length")
    ED = _param(spec, "end_d")
    end_len = (TL - ML) / 2.0
    s = 9.0
    x0 = 170.0
    cy = 430.0
    total_px = TL * s
    x_end = x0 + total_px
    mid_x0 = x0 + end_len * s
    mid_x1 = x0 + (end_len + ML) * s
    mid_h = MD / 2 * s
    end_h = ED / 2 * s
    c.rect(x0, cy - end_h, mid_x0, cy + end_h, width=4)
    c.rect(mid_x0, cy - mid_h, mid_x1, cy + mid_h, width=4)
    c.rect(mid_x1, cy - end_h, x_end, cy + end_h, width=4)
    c.dashed((x0 - 30, cy), (x_end + 30, cy), width=2, fill=GRAY)
    c.dim_h(x0, x_end, cy + mid_h + 76, f"{TL:g}", ext_y=cy + end_h)
    c.dim_h(mid_x0, mid_x1, cy - mid_h - 80, f"{ML:g}", ext_y=cy - mid_h)
    c.dim_h(x0, mid_x0, cy - mid_h - 160, f"{end_len:g}", ext_y=cy - end_h)
    c.leader((mid_x0 + mid_x1) / 2 + 120, cy - mid_h, 990, cy - mid_h - 250, f"Ø{MD:g}")
    c.leader(mid_x1 + 30, cy + end_h, 1130, cy + mid_h + 70, f"2×Ø{ED:g}")
    c.view_label((x0 + x_end) / 2, cy + mid_h + 175, "FRONT VIEW (STEPPED SHAFT)")
    return [
        _ann("total_length", TL, f"{TL:g}", "front", aliases=("总长", "总长度", "length", "overall length", "total length")),
        _ann("middle_d", MD, f"Ø{MD:g}", "front", aliases=("中段直径", "中段外径", "middle diameter", "center diameter", "middle_d", "d")),
        _ann("middle_length", ML, f"{ML:g}", "front", aliases=("中段长度", "中段长", "middle length", "center length", "middle_length")),
        _ann("end_d", ED, f"2×Ø{ED:g}", "front", aliases=("端部直径", "两端直径", "端径", "end diameter", "end_d", "shaft end diameter")),
        _ann("end_len", end_len, f"{end_len:g}", "front", aliases=("端段长", "端段长度", "端部长度", "end length", "end segment length", "end_len")),
    ]


def layout_p06(c: Canvas, spec: dict[str, Any]) -> list[dict[str, Any]]:
    D = _param(spec, "outer_d")
    T = _param(spec, "thickness")
    B = _param(spec, "bore_d")
    bd = _param(spec, "bolt_d")
    pcd = _param(spec, "bolt_pcd")
    s = 7.0
    cx, cy = 540.0, 480.0
    R = D / 2 * s
    c.circle(cx, cy, R, width=4)
    c.circle(cx, cy, B / 2 * s, width=4)
    c.dashed((cx - R - 24, cy), (cx + R + 24, cy), width=2, fill=GRAY)
    c.dashed((cx, cy - R - 24), (cx, cy + R + 24), width=2, fill=GRAY)
    import math

    steps = 72
    for i in range(0, steps, 2):
        a0 = math.radians(360.0 * i / steps)
        a1 = math.radians(360.0 * (i + 1) / steps)
        c.line(
            (cx + pcd / 2 * s * math.cos(a0), cy - pcd / 2 * s * math.sin(a0)),
            (cx + pcd / 2 * s * math.cos(a1), cy - pcd / 2 * s * math.sin(a1)),
            2,
            GRAY,
        )
    for ang in (0, 90, 180, 270):
        a = math.radians(ang)
        bx, by = cx + pcd / 2 * s * math.cos(a), cy - pcd / 2 * s * math.sin(a)
        c.circle(bx, by, bd / 2 * s, width=4)
    c.leader(cx + R * math.cos(math.radians(45)), cy - R * math.sin(math.radians(45)), 870, 170, f"Ø{D:g}")
    c.leader(cx - (B / 2 * s) * math.cos(math.radians(45)), cy + (B / 2 * s) * math.sin(math.radians(45)), 230, 830, f"Ø{B:g}")
    c.leader(cx + pcd / 2 * s + bd / 2 * s * 0.7, cy - bd / 2 * s * 0.7, 870, 420, f"4×Ø{bd:g}")
    a = math.radians(120)
    px, py = cx + pcd / 2 * s * math.cos(a), cy - pcd / 2 * s * math.sin(a)
    c.leader(px, py, 240, 250, f"PCD Ø{pcd:g}")
    c.view_label(cx, cy + R + 40, "TOP VIEW")
    sy0 = 880.0
    sx0 = cx - R
    c.rect(sx0, sy0, sx0 + 2 * R, sy0 + T * s, width=4)
    c.dim_v(sy0, sy0 + T * s, sx0 + 2 * R + 70, f"{T:g}", ext_x=sx0 + 2 * R, side="right")
    c.view_label(cx, sy0 + T * s + 42, "SIDE VIEW")
    return [
        _ann("outer_d", D, f"Ø{D:g}", "top", aliases=("外径", "圆盘外径", "outer diameter", "od", "diameter")),
        _ann("thickness", T, f"{T:g}", "side", aliases=("厚度", "圆盘厚度", "厚", "thk", "t")),
        _ann("bore_d", B, f"Ø{B:g}", "top", aliases=("中心通孔", "中心孔", "内孔", "孔径", "bore", "bore diameter")),
        _ann("bolt_d", bd, f"4×Ø{bd:g}", "top", aliases=("螺栓孔", "螺栓孔直径", "bolt hole", "hole diameter", "bolt_d")),
        _ann("bolt_pcd", pcd, f"PCD Ø{pcd:g}", "top", aliases=("分度圆", "分度圆直径", "pcd", "pitch circle", "bolt circle", "bolt_pcd")),
    ]


def layout_p07(c: Canvas, spec: dict[str, Any]) -> list[dict[str, Any]]:
    BD = _param(spec, "body_d")
    FD = _param(spec, "flange_d")
    FT = _param(spec, "flange_thickness")
    TL = _param(spec, "total_length")
    BORE = _param(spec, "bore_d")
    s = 12.0
    cx = 540.0
    bottom = 920.0
    top = bottom - TL * s
    flange_top = bottom - FT * s
    fx0, fx1 = cx - FD / 2 * s, cx + FD / 2 * s
    bx0, bx1 = cx - BD / 2 * s, cx + BD / 2 * s
    bore_x0, bore_x1 = cx - BORE / 2 * s, cx + BORE / 2 * s
    c.rect(fx0, flange_top, fx1, bottom, width=4)
    c.rect(bx0, top, bx1, flange_top, width=4)
    # bore edges (section-style) + centre line
    c.line((bore_x0, top), (bore_x0, bottom), 4)
    c.line((bore_x1, top), (bore_x1, bottom), 4)
    c.dashed((cx, top - 24), (cx, bottom + 24), width=2, fill=GRAY)
    c.dim_h(bx0, bx1, top - 62, f"Ø{BD:g}", ext_y=top)
    c.dim_h(bore_x0, bore_x1, (top + flange_top) / 2, f"Ø{BORE:g}")
    c.dim_h(fx0, fx1, bottom + 66, f"Ø{FD:g}", ext_y=bottom)
    c.dim_v(flange_top, bottom, fx1 + 66, f"{FT:g}", ext_x=fx1, side="right")
    c.dim_v(top, bottom, fx0 - 66, f"{TL:g}", ext_x=fx0, side="left")
    c.view_label(cx, bottom + 112, "FRONT VIEW (SECTION)")
    return [
        _ann("body_d", BD, f"Ø{BD:g}", "front", aliases=("管身外径", "管身直径", "body diameter", "body od", "body_d")),
        _ann("flange_d", FD, f"Ø{FD:g}", "front", aliases=("法兰外径", "法兰直径", "flange diameter", "flange od", "flange_d")),
        _ann("flange_thickness", FT, f"{FT:g}", "front", aliases=("法兰厚", "法兰厚度", "flange thickness", "flange_thickness")),
        _ann("total_length", TL, f"{TL:g}", "front", aliases=("总长", "总长度", "长度", "total length", "total_length")),
        _ann("bore_d", BORE, f"Ø{BORE:g}", "front", aliases=("中心通孔", "中心孔", "内孔", "孔径", "bore", "bore diameter")),
    ]


def layout_p08(c: Canvas, spec: dict[str, Any]) -> list[dict[str, Any]]:
    L, W, H = _param(spec, "length"), _param(spec, "width"), _param(spec, "height")
    SL, SW = _param(spec, "slot_length"), _param(spec, "slot_width")
    d = _param(spec, "hole_d")
    s = 7.0
    x0, y0 = 160.0, 120.0
    x1, y1 = x0 + L * s, y0 + W * s
    c.rect(x0, y0, x1, y1, width=4)
    # centred slot 20x20
    sx0 = x0 + (L / 2 - SL / 2) * s
    sx1 = x0 + (L / 2 + SL / 2) * s
    sy0 = y0 + (W / 2 - SW / 2) * s
    sy1 = y0 + (W / 2 + SW / 2) * s
    c.rect(sx0, sy0, sx1, sy1, width=4)
    hole_pts = [(10.0, 10.0), (70.0, 10.0), (10.0, 30.0), (70.0, 30.0)]
    for hx, hy in hole_pts:
        cx, cy = x0 + hx * s, y1 - hy * s
        c.circle(cx, cy, d / 2 * s, width=4)
        c.dashed((cx - 20, cy), (cx + 20, cy), dash=7, gap=5, width=1, fill=LIGHT)
        c.dashed((cx, cy - 20), (cx, cy + 20), dash=7, gap=5, width=1, fill=LIGHT)
    c.dim_h(x0, x1, y0 - 56, f"{L:g}", ext_y=y0)
    c.dim_v(y0, y1, x0 - 64, f"{W:g}", ext_x=x0, side="left")
    c.dim_h(sx0, sx1, (sy0 + sy1) / 2 + 4, f"{SL:g}")
    c.dim_v(sy0, sy1, sx1 + 66, f"{SW:g}", ext_x=sx1, side="right")
    c.leader(x0 + 70 * s, y1 - 30 * s, x1 + 90, y0 + 40, f"4×Ø{d:g}")
    c.dim_h(x0, x0 + 10 * s, y1 + 56, "10", ext_y=y1)
    c.dim_h(x0, x0 + 70 * s, y1 + 112, "70", ext_y=y1)
    c.dim_v(y1 - 10 * s, y1, x1 + 66, "10", ext_x=x1, side="right")
    c.dim_v(y1 - 30 * s, y1, x1 + 122, "30", ext_x=x1, side="right")
    c.view_label((x0 + x1) / 2, y1 + 165, "TOP VIEW")
    fy0 = y1 + 230
    fy1 = fy0 + H * s
    c.rect(x0, fy0, x1, fy1, width=4)
    # hidden slot walls in front view
    c.dashed((sx0, fy0), (sx0, fy1), width=2, fill=GRAY)
    c.dashed((sx1, fy0), (sx1, fy1), width=2, fill=GRAY)
    c.dim_v(fy0, fy1, x1 + 66, f"{H:g}", ext_x=x1, side="right")
    c.view_label((x0 + x1) / 2, fy1 + 44, "FRONT VIEW")
    return [
        _ann("length", L, f"{L:g}", "top", aliases=("块长", "长", "长度", "length_x", "x")),
        _ann("width", W, f"{W:g}", "top", aliases=("块宽", "宽", "宽度", "width_y", "y")),
        _ann("height", H, f"{H:g}", "front", aliases=("块高", "高", "高度", "thickness", "z")),
        _ann("slot_length", SL, f"{SL:g}", "top", aliases=("槽长", "方槽长", "通槽长", "slot length", "slot_length")),
        _ann("slot_width", SW, f"{SW:g}", "top", aliases=("槽宽", "方槽宽", "通槽宽", "slot width", "slot_width")),
        _ann("hole_d", d, f"4×Ø{d:g}", "top", aliases=("孔径", "通孔直径", "孔直径", "hole diameter", "hole_dia")),
        _ann("hole_x1", 10.0, "10", "top", aliases=("左列孔 x", "孔 x 坐标", "hole x1", "left hole x", "x1")),
        _ann("hole_x2", 70.0, "70", "top", aliases=("右列孔 x", "孔 x 坐标", "hole x2", "right hole x", "x2")),
        _ann("hole_y1", 10.0, "10", "top", aliases=("下排孔 y", "孔 y 坐标", "hole y1", "bottom hole y", "y1")),
        _ann("hole_y2", 30.0, "30", "top", aliases=("上排孔 y", "孔 y 坐标", "hole y2", "top hole y", "y2")),
    ]


def layout_p09(c: Canvas, spec: dict[str, Any]) -> list[dict[str, Any]]:
    BL = _param(spec, "base_length")
    BW = _param(spec, "base_width")
    BH = _param(spec, "base_height")
    FW = _param(spec, "fin_width")
    FH = _param(spec, "fin_height")
    pitch = _param(spec, "fin_pitch")
    s = 6.0
    x0, y0 = 150.0, 130.0
    x1, y1 = x0 + BL * s, y0 + BW * s
    c.rect(x0, y0, x1, y1, width=4)
    fin_ys = [(i - 2) * pitch for i in range(5)]  # -24..24 from centre
    cy_part = y0 + BW / 2 * s
    for yc in fin_ys:
        py = cy_part - yc * s
        c.rect(x0, py - FW / 2 * s, x1, py + FW / 2 * s, width=3)
    c.dim_h(x0, x1, y0 - 56, f"{BL:g}", ext_y=y0)
    c.dim_v(y0, y1, x0 - 64, f"{BW:g}", ext_x=x0, side="left")
    c.leader(x1, cy_part, x1 + 90, cy_part - 150, f"5×{FW:g}")
    # pitch between the middle fin and the next fin above it
    py_a = cy_part - 0 * s
    py_b = cy_part - pitch * s
    c.dim_v(py_b, py_a, x1 + 66, f"{pitch:g}", ext_x=x1, side="right")
    c.view_label((x0 + x1) / 2, y1 + 44, "TOP VIEW")
    # front view: base 60x5 + fin block 60x20 on top
    fy_bottom = 800.0
    fy_base_top = fy_bottom - BH * s
    fy_top = fy_base_top - FH * s
    c.rect(x0, fy_base_top, x1, fy_bottom, width=4)
    c.rect(x0, fy_top, x1, fy_base_top, width=4)
    c.dim_v(fy_base_top, fy_bottom, x1 + 66, f"{BH:g}", ext_x=x1, side="right")
    c.dim_v(fy_top, fy_base_top, x1 + 122, f"{FH:g}", ext_x=x1, side="right")
    c.view_label((x0 + x1) / 2, fy_bottom + 44, "FRONT VIEW")
    return [
        _ann("base_length", BL, f"{BL:g}", "top", aliases=("底板长", "长", "长度", "length", "base length")),
        _ann("base_width", BW, f"{BW:g}", "top", aliases=("底板宽", "宽", "宽度", "width", "base width")),
        _ann("base_height", BH, f"{BH:g}", "front", aliases=("底板厚", "底板高度", "base thickness", "base height", "thickness")),
        _ann("fin_width", FW, f"5×{FW:g}", "top", aliases=("鳍片厚", "鳍片宽度", "fin thickness", "fin width", "fin_width")),
        _ann("fin_height", FH, f"{FH:g}", "front", aliases=("鳍片高", "鳍片高度", "fin height", "fin_height")),
        _ann("fin_pitch", pitch, f"{pitch:g}", "top", aliases=("鳍片间距", "节距", "pitch", "fin pitch", "fin_pitch", "spacing")),
    ]


def layout_p10(c: Canvas, spec: dict[str, Any]) -> list[dict[str, Any]]:
    L, W, T = _param(spec, "length"), _param(spec, "width"), _param(spec, "thickness")
    d = _param(spec, "hole_d")
    cbd = _param(spec, "counterbore_d")
    cbdepth = _param(spec, "counterbore_depth")
    x1p, x2p, yp = _param(spec, "hole_x1"), _param(spec, "hole_x2"), _param(spec, "hole_y")
    s = 7.0
    x0, y0 = 160.0, 130.0
    x1, y1 = x0 + L * s, y0 + W * s
    c.rect(x0, y0, x1, y1, width=4)
    for hx in (x1p, x2p):
        cx, cy = x0 + hx * s, y1 - yp * s
        c.circle(cx, cy, cbd / 2 * s, width=4)
        c.circle(cx, cy, d / 2 * s, width=4)
        c.dashed((cx - cbd / 2 * s - 16, cy), (cx + cbd / 2 * s + 16, cy), dash=8, gap=6, width=1, fill=LIGHT)
        c.dashed((cx, cy - cbd / 2 * s - 16), (cx, cy + cbd / 2 * s + 16), dash=8, gap=6, width=1, fill=LIGHT)
    c.dim_h(x0, x1, y0 - 56, f"{L:g}", ext_y=y0)
    c.dim_v(y0, y1, x0 - 64, f"{W:g}", ext_x=x0, side="left")
    c.dim_h(x0, x0 + x1p * s, y1 + 56, f"{x1p:g}", ext_y=y1)
    c.dim_h(x0, x0 + x2p * s, y1 + 112, f"{x2p:g}", ext_y=y1)
    c.dim_v(y1 - yp * s, y1, x1 + 64, f"{yp:g}", ext_x=x1, side="right")
    hx2 = x0 + x2p * s
    hy = y1 - yp * s
    import math

    c.leader(hx2 + d / 2 * s * math.cos(math.radians(45)), hy - d / 2 * s * math.sin(math.radians(45)), 1000, y0 + 40, f"2×Ø{d:g}")
    c.leader(hx2 + cbd / 2 * s * math.cos(math.radians(45)), hy - cbd / 2 * s * math.sin(math.radians(45)), 1000, y0 + 140, f"Ø{cbd:g}")
    c.view_label((x0 + x1) / 2, y1 + 168, "TOP VIEW")
    # front section view: plate + two counterbored holes
    fy_bottom = 800.0
    fy_top = fy_bottom - T * s
    c.rect(x0, fy_top, x1, fy_bottom, width=4)
    cb_bottom = fy_top + cbdepth * s
    for hx in (x1p, x2p):
        cx = x0 + hx * s
        # counterbore notch from the top surface down to cb_bottom
        c.line((cx - cbd / 2 * s, fy_top), (cx - cbd / 2 * s, cb_bottom), 3)
        c.line((cx + cbd / 2 * s, fy_top), (cx + cbd / 2 * s, cb_bottom), 3)
        c.line((cx - cbd / 2 * s, cb_bottom), (cx - d / 2 * s, cb_bottom), 3)
        c.line((cx + cbd / 2 * s, cb_bottom), (cx + d / 2 * s, cb_bottom), 3)
        # through hole from cb_bottom to the bottom surface
        c.line((cx - d / 2 * s, cb_bottom), (cx - d / 2 * s, fy_bottom), 3)
        c.line((cx + d / 2 * s, cb_bottom), (cx + d / 2 * s, fy_bottom), 3)
    c.leader(hx2 + cbd / 2 * s, (fy_top + cb_bottom) / 2, 1000, fy_top - 90, f"{cbdepth:g}")
    c.dim_v(fy_top, fy_bottom, x1 + 64, f"{T:g}", ext_x=x1, side="right")
    c.view_label((x0 + x1) / 2, fy_bottom + 44, "FRONT SECTION VIEW")
    return [
        _ann("length", L, f"{L:g}", "top", aliases=("板长", "长", "长度", "length_x", "x")),
        _ann("width", W, f"{W:g}", "top", aliases=("板宽", "宽", "宽度", "width_y", "y")),
        _ann("thickness", T, f"{T:g}", "front", aliases=("板厚", "厚度", "厚", "thk", "thickness_z")),
        _ann("hole_d", d, f"2×Ø{d:g}", "top", aliases=("通孔直径", "通孔", "孔径", "hole diameter", "through hole", "hole_dia")),
        _ann("counterbore_d", cbd, f"Ø{cbd:g}", "top", aliases=("沉孔直径", "沉孔", "counterbore diameter", "counterbore", "cbore_d")),
        _ann("counterbore_depth", cbdepth, f"{cbdepth:g}", "front", aliases=("沉孔深度", "沉孔深", "counterbore depth", "cbore depth", "depth")),
        _ann("hole_x1", x1p, f"{x1p:g}", "top", aliases=("第一个孔 x", "孔1 x", "hole 1 x", "first hole x", "x1")),
        _ann("hole_x2", x2p, f"{x2p:g}", "top", aliases=("第二个孔 x", "孔2 x", "hole 2 x", "second hole x", "x2")),
        _ann("hole_y", yp, f"{yp:g}", "top", aliases=("孔 y", "两孔 y", "hole y", "hole row y", "y1")),
    ]


LAYOUTS: dict[str, LayoutFn] = {
    "P01": layout_p01,
    "P02": layout_p02,
    "P03": layout_p03,
    "P04": layout_p04,
    "P05": layout_p05,
    "P06": layout_p06,
    "P07": layout_p07,
    "P08": layout_p08,
    "P09": layout_p09,
    "P10": layout_p10,
}


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------
def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build_fixtures(out_dir: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    images: list[dict[str, Any]] = []
    gt_images: list[dict[str, Any]] = []
    for idx, (part_id, image_id) in enumerate(zip(PART_IDS, IMAGE_IDS), start=1):
        spec_path = PARTS_DIR / f"{part_id}.json"
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        part_type = str(spec["part_type"])
        canvas = Canvas(idx, part_type)
        annotations = LAYOUTS[part_id](canvas, spec)
        for j, ann in enumerate(annotations, start=1):
            ann["id"] = f"D{j}"
        fname = f"{image_id}.png"
        fpath = out_dir / fname
        canvas.save(fpath)
        data = fpath.read_bytes()
        img = Image.open(fpath)
        width, height = img.size
        images.append(
            {
                "image_id": image_id,
                "filename": fname,
                "view_type": VIEW_TYPE,
                "drawing_kind": DRAWING_KIND,
                "mime_type": "image/png",
                "width": width,
                "height": height,
                "bytes": len(data),
                "sha256": _sha256_bytes(data),
            }
        )
        gt_images.append(
            {
                "image_id": image_id,
                "filename": fname,
                "source_part": part_id,
                "part_type": part_type,
                "view_type": VIEW_TYPE,
                "drawing_kind": DRAWING_KIND,
                "annotation_count": len(annotations),
                "annotations": annotations,
                "critical_annotation_ids": [a["id"] for a in annotations if a["critical"]],
            }
        )
    manifest = {
        "schema_version": MANIFEST_SCHEMA,
        "subject": "public drawing -> PartSpec VLM evaluation fixtures (public parts P01–P10)",
        "note": (
            "image_id manifest only: NO ground-truth values, labels or answers are included. "
            "Ground truth is held by the scoring side only and is not part of this file. "
            "view_type is the VLMImage enum value (dimensioned_photo); drawing_kind records the "
            "orthographic engineering-drawing style."
        ),
        "image_count": len(images),
        "images": images,
    }
    ground_truth = {
        "schema_version": GROUND_TRUTH_SCHEMA,
        "note": (
            "SCORING-SIDE ONLY — holds every dimension annotation printed on the drawings "
            "(label, value_mm, display text, view, criticality, label aliases). "
            "Do not send this file to the VLM."
        ),
        "tolerance_mm": 0.05,
        "confidence_threshold": 0.8,
        "image_count": len(gt_images),
        "total_annotations": sum(g["annotation_count"] for g in gt_images),
        "images": gt_images,
    }
    _write_json(out_dir / "manifest_public_images.json", manifest)
    _write_json(out_dir / "ground_truth_dims.json", ground_truth)
    return {"manifest": manifest, "ground_truth": ground_truth}


def _write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# Verification helpers (also reused by tests)
# ---------------------------------------------------------------------------
_MANIFEST_ALLOWED_KEYS = frozenset(
    {"image_id", "filename", "view_type", "drawing_kind", "mime_type", "width", "height", "bytes", "sha256"}
)
_MANIFEST_FORBIDDEN_KEYS = frozenset(
    {
        "annotations",
        "annotation_count",
        "ground_truth",
        "value_mm",
        "values",
        "dims",
        "dimensions",
        "parameters",
        "features",
        "prompt",
        "answer",
        "source_part",
        "critical_annotation_ids",
        "aliases",
        "display",
        "label",
    }
)


def _all_string_values(obj: Any, *, include_keys: bool = True) -> list[str]:
    """All string scalars (and optionally keys) in a JSON structure.

    Numeric scalars are never collected: structural metadata (width/height/
    bytes/image_count) is not ground truth and would only create false alarms.
    """
    out: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if include_keys:
                out.append(str(k))
            out.extend(_all_string_values(v, include_keys=include_keys))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_all_string_values(v, include_keys=include_keys))
    elif isinstance(obj, str):
        out.append(obj)
    return out


def verify_fixtures(out_dir: Path) -> dict[str, Any]:
    """Verify the generated PNGs, manifest cleanliness and ground-truth table."""
    manifest_path = out_dir / "manifest_public_images.json"
    gt_path = out_dir / "ground_truth_dims.json"
    issues: list[str] = []
    if not manifest_path.exists():
        return {"ok": False, "issues": [f"missing {manifest_path}"]}
    if not gt_path.exists():
        return {"ok": False, "issues": [f"missing {gt_path}"]}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    gt = json.loads(gt_path.read_text(encoding="utf-8"))
    images = manifest.get("images", [])
    gt_images = {g["image_id"]: g for g in gt.get("images", [])}
    if len(images) != 10:
        issues.append(f"expected 10 manifest images, got {len(images)}")
    image_ids = [e.get("image_id") for e in images]
    if len(set(image_ids)) != len(image_ids):
        issues.append("image_id values are not unique")
    if set(image_ids) != set(gt_images):
        issues.append("manifest image_ids and ground-truth image_ids differ")
    per_image: list[dict[str, Any]] = []
    for entry in images:
        iid = entry.get("image_id")
        fpath = out_dir / str(entry.get("filename", ""))
        if not fpath.exists():
            issues.append(f"{iid}: missing file {entry.get('filename')}")
            continue
        data = fpath.read_bytes()
        sha = _sha256_bytes(data)
        img = Image.open(fpath)
        width, height = img.size
        rgb = img.convert("RGB")
        # non-blank: count pixels that are not near-white via a coarse sample
        small = rgb.resize((160, 110))
        getter = getattr(small, "get_flattened_data", None) or small.getdata
        pixels = list(getter())
        non_white = sum(1 for p in pixels if min(p) < 220)
        non_white_ratio = non_white / len(pixels)
        checks = {
            "exists": True,
            "bytes_match": entry.get("bytes") == len(data),
            "sha256_match": entry.get("sha256") == sha,
            "size_match": (entry.get("width"), entry.get("height")) == (width, height),
            "min_size_ok": width >= 800 and height >= 600,
            "non_blank": non_white_ratio >= 0.01,
        }
        for name, ok in checks.items():
            if not ok:
                issues.append(f"{iid}: {name} failed")
        if iid not in gt_images:
            issues.append(f"{iid}: missing ground truth")
        per_image.append(
            {
                "image_id": iid,
                "filename": entry.get("filename"),
                "width": width,
                "height": height,
                "bytes": len(data),
                "sha256": sha,
                "non_white_ratio": round(non_white_ratio, 4),
                "ok": all(checks.values()),
            }
        )
    # ---- manifest leak scan ------------------------------------------------
    def _walk_keys(obj: Any) -> set[str]:
        keys: set[str] = set()
        if isinstance(obj, dict):
            for k, v in obj.items():
                keys.add(str(k))
                keys |= _walk_keys(v)
        elif isinstance(obj, list):
            for v in obj:
                keys |= _walk_keys(v)
        return keys

    all_keys = _walk_keys(manifest)
    forbidden_hit = sorted(all_keys & _MANIFEST_FORBIDDEN_KEYS)
    if forbidden_hit:
        issues.append(f"manifest contains forbidden keys: {forbidden_hit}")
    for entry in images:
        extra = set(entry.keys()) - _MANIFEST_ALLOWED_KEYS
        if extra:
            issues.append(f"manifest entry {entry.get('image_id')} has unexpected keys: {sorted(extra)}")
    # exact display strings must not appear as any JSON scalar in the manifest
    display_values: set[str] = set()
    for g in gt.get("images", []):
        for a in g.get("annotations", []):
            display_values.add(str(a.get("display")))
    manifest_scalars = set(_all_string_values(manifest, include_keys=False))
    leaked_displays = sorted(display_values & manifest_scalars)
    if leaked_displays:
        issues.append(f"manifest leaks ground-truth display strings: {leaked_displays}")
    # total annotation count
    total_annotations = sum(len(g.get("annotations", [])) for g in gt.get("images", []))
    if total_annotations != gt.get("total_annotations"):
        issues.append("ground_truth total_annotations does not match per-image sum")
    return {
        "ok": not issues,
        "issues": issues,
        "image_count": len(images),
        "unique_image_ids": len(set(image_ids)),
        "total_annotations": total_annotations,
        "manifest_leak_scan": {
            "forbidden_keys_found": forbidden_hit,
            "leaked_display_values": leaked_displays,
            "manifest_scalars_checked": len(manifest_scalars),
        },
        "images": per_image,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", default=str(DEFAULT_OUT), help="output directory")
    p.add_argument("--verify", action="store_true", help="run verification after generation")
    p.add_argument("--verify-only", action="store_true", help="only verify existing files")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    out_dir = Path(args.out)
    if not args.verify_only:
        build_fixtures(out_dir)
        print(f"generated 10 fixtures in {out_dir}")
    if args.verify or args.verify_only:
        report = verify_fixtures(out_dir)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
