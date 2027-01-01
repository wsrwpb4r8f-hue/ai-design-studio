"""真实 build123d 建模 + 解析公式对照（选项 B 第三棒）。

对 ``ais.templates.catalog`` 中 10 个参数化模板逐一：
  * ``analytic_geometry(template_id, params)`` 给出纯数学解析包围盒/体积/实体数；
  * ``build_shape(...)`` 用 build123d 0.15 真建模（B-rep）；
  * ``build_template(template_id, params)`` 建模 → 实测包围盒/体积/实体数/``is_valid``
    → 与解析公式对照（包围盒每向偏差 ≤ 0.05 mm、体积相对偏差 ≤ 0.1%），
    任一不符即返回结构化错误 ``GEOMETRY_ANALYTIC_MISMATCH``，**绝不出假几何**；
  * ``export_step_bytes`` / ``export_stl_bytes`` 导出真实 STEP / STL 字节。

错误信封（与仓内其它模块一致）：::

    {"ok": false, "template_id": "...",
     "error": {"code": "...", "message": "...", "issues": [...]}}

``code`` 取值：``UNKNOWN_TEMPLATE`` / ``INVALID_PARAMETERS``（issues 内细分
``UNKNOWN_PARAMETER`` / ``INVALID_PARAMETER_TYPE`` / ``PARAM_OUT_OF_RANGE`` /
``CROSS_PARAM_CONSTRAINT``）/ ``GEOMETRY_BUILD_FAILED`` / ``GEOMETRY_INVALID`` /
``GEOMETRY_ANALYTIC_MISMATCH``。任何坏参数都不会抛未捕获异常。

坐标约定：所有模板都放在第一象限/原点对齐（最小包围盒角）便于出图与测量：
X/Y 居中或自 0 起、Z 自 0 起（见各模板说明）。
"""

from __future__ import annotations

import io
import math
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping

from ais.templates.catalog import (
    EXPECTED_SOLID_COUNT,
    get_template,
    validate_params,
)

# 解析对照容差（硬门禁）
BBOX_TOLERANCE_MM = 0.05
VOLUME_REL_TOLERANCE = 1e-3

# 固定 STEP 时间戳，保证同一参数导出字节可复现（不含运行时刻）
_STEP_TIMESTAMP = "2027-01-01T00:00:00"

# build123d 延迟导入：目录/校验模块可零引擎依赖导入；无 build123d 时调用建模才报错
try:  # pragma: no cover - depends on environment
    import build123d as _bd
except Exception:  # pragma: no cover
    _bd = None


class TemplateError(ValueError):
    """Structured template error carrying a stable code and issue list."""

    def __init__(self, code: str, message: str, *, template_id: str | None = None, issues: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.template_id = template_id
        self.issues = list(issues or [])

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.issues:
            err["issues"] = self.issues
        return {"ok": False, "template_id": self.template_id, "error": err}


# --------------------------------------------------------------------------- #
# 解析几何（纯数学，不调用 build123d）
# --------------------------------------------------------------------------- #
def _shaft_groove_chamfer_volume(d: float, c: float) -> float:
    """外圆棱边 45° 等距倒角去除的圆台环体积 = π c² (3d - 2c) / 6。"""
    return math.pi * c * c * (3.0 * d - 2.0 * c) / 6.0


def _analytic_shaft(p: Mapping[str, float]) -> tuple[list[float], float, int]:
    d1, l1, d2, l2, d3, l3, c = p["d1"], p["l1"], p["d2"], p["l2"], p["d3"], p["l3"], p["chamfer"]
    vol = math.pi / 4.0 * (d1 * d1 * l1 + d2 * d2 * l2 + d3 * d3 * l3)
    if c > 0:
        vol -= _shaft_groove_chamfer_volume(d1, c) + _shaft_groove_chamfer_volume(d3, c)
    return [d1, d1, l1 + l2 + l3], vol, 1


def _analytic_bushing(p: Mapping[str, float]) -> tuple[list[float], float, int]:
    fd, ft, od, L, bd = p["flange_d"], p["flange_t"], p["od"], p["length"], p["bore_d"]
    vol = math.pi / 4.0 * ((fd * fd - bd * bd) * ft + (od * od - bd * bd) * (L - ft))
    return [fd, fd, L], vol, 1


def _analytic_standoff(p: Mapping[str, float]) -> tuple[list[float], float, int]:
    af, L, hd = p["af"], p["length"], p["hole_d"]
    area = math.sqrt(3.0) / 2.0 * af * af - math.pi / 4.0 * hd * hd
    vol = area * L
    return [2.0 * af / math.sqrt(3.0), af, L], vol, 1


def _analytic_u_bracket(p: Mapping[str, float]) -> tuple[list[float], float, int]:
    W, D, H, t, hd = p["width"], p["depth"], p["height"], p["thickness"], p["hole_d"]
    vol = D * (W * t + 2.0 * t * (H - t)) - 4.0 * (math.pi / 4.0 * hd * hd * t)
    return [W, D, H], vol, 1


def _analytic_enclosure(p: Mapping[str, float]) -> tuple[list[float], float, int]:
    L, W, H = p["length"], p["width"], p["height"]
    t, lid_t = p["wall"], p["lid_t"]
    pd, ph, phd = p["post_d"], p["post_h"], p["post_hole_d"]
    tray = L * W * H - (L - 2.0 * t) * (W - 2.0 * t) * (H - t)
    bosses = 4.0 * (math.pi / 4.0 * (pd * pd - phd * phd) * ph)
    lid = L * W * lid_t
    return [L, W, H + lid_t], tray + bosses + lid, 2


def _analytic_ribbed(p: Mapping[str, float]) -> tuple[list[float], float, int]:
    L, W, t, hd, Hg, g = p["length"], p["width"], p["thickness"], p["hole_d"], p["rib_height"], p["rib_thickness"]
    vol = L * W * t - 4.0 * (math.pi / 4.0 * hd * hd * t) + 2.0 * (0.5 * L * Hg * g)
    return [L, W, t + Hg], vol, 1


def _pulley_groove_width(p: Mapping[str, float]) -> float:
    return 2.0 * p["groove_depth"] * math.tan(math.radians(p["groove_angle_deg"] / 2.0))


def _analytic_pulley(p: Mapping[str, float]) -> tuple[list[float], float, int]:
    R = p["od"] / 2.0
    r = p["bore_d"] / 2.0
    W = p["width"]
    gd = p["groove_depth"]
    gw = _pulley_groove_width(p)
    # 去掉的 V 槽回转体 = 2π × 三角形面积 × 形心半径（帕普斯定理），形心半径 = R - gd/3
    removed = math.pi * gw * gd * (R - gd / 3.0)
    vol = math.pi * R * R * W - math.pi * r * r * W - removed
    return [p["od"], p["od"], W], vol, 1


def _analytic_tslot(p: Mapping[str, float]) -> tuple[list[float], float, int]:
    L, W, H = p["length"], p["width"], p["height"]
    nw, nh, sw, sh = p["neck_w"], p["neck_h"], p["slot_w"], p["slot_h"]
    vol = L * (W * H - nw * nh - sw * (sh - nh))
    return [L, W, H], vol, 1


def _analytic_heatsink(p: Mapping[str, float]) -> tuple[list[float], float, int]:
    L, W, t = p["length"], p["width"], p["base_t"]
    n, f, hf = int(p["fin_count"]), p["fin_t"], p["fin_h"]
    vol = L * W * t + n * L * f * hf
    return [L, W, t + hf], vol, 1


def _pillow_center_z(p: Mapping[str, float]) -> float:
    return p["base_t"] + p["housing_d"] / 2.0 - p["embed"]


def _analytic_pillow(p: Mapping[str, float]) -> tuple[list[float], float, int]:
    L, W, t = p["length"], p["width"], p["base_t"]
    R = p["housing_d"] / 2.0
    bw, embed, bd, hd = p["housing_w"], p["embed"], p["bore_d"], p["bolt_d"]
    # 圆柱嵌入底板部分（圆弓形截面 × 宽度）：d = 圆心到底板顶面距离 = R - embed
    d = R - embed
    seg_area = R * R * math.acos(d / R) - d * math.sqrt(R * R - d * d)
    plate = L * W * t - 2.0 * (math.pi / 4.0 * hd * hd * t)
    boss = math.pi * R * R * bw - bw * seg_area - math.pi / 4.0 * bd * bd * bw
    z_top = _pillow_center_z(p) + R
    return [L, W, z_top], plate + boss, 1


_ANALYTIC: dict[str, Callable[[Mapping[str, float]], tuple[list[float], float, int]]] = {
    "shaft_stepped": _analytic_shaft,
    "bushing_flanged": _analytic_bushing,
    "spacer_standoff": _analytic_standoff,
    "u_bracket": _analytic_u_bracket,
    "enclosure_box": _analytic_enclosure,
    "ribbed_gusset_plate": _analytic_ribbed,
    "pulley_grooved": _analytic_pulley,
    "t_slot_block": _analytic_tslot,
    "heatsink_fin_base": _analytic_heatsink,
    "bearing_housing_pillow": _analytic_pillow,
}


# --------------------------------------------------------------------------- #
# 真实 build123d 建模
# --------------------------------------------------------------------------- #
def _require_build123d() -> Any:
    if _bd is None:  # pragma: no cover - environment without build123d
        raise TemplateError("ENGINE_UNAVAILABLE", "build123d is not installed in this environment")
    return _bd


def _build_shaft(p: Mapping[str, float]) -> Any:
    bd = _require_build123d()
    d1, l1, d2, l2, d3, l3, c = p["d1"], p["l1"], p["d2"], p["l2"], p["d3"], p["l3"], p["chamfer"]
    zmin = (bd.Align.CENTER, bd.Align.CENTER, bd.Align.MIN)
    part = bd.Cylinder(d1 / 2.0, l1, align=zmin)
    part += bd.Pos(0, 0, l1) * bd.Cylinder(d2 / 2.0, l2, align=zmin)
    part += bd.Pos(0, 0, l1 + l2) * bd.Cylinder(d3 / 2.0, l3, align=zmin)
    if c > 0:
        total = l1 + l2 + l3
        edges = [
            e
            for e in part.edges().filter_by(bd.GeomType.CIRCLE)
            if abs(e.arc_center.Z) <= 1e-6 or abs(e.arc_center.Z - total) <= 1e-6
        ]
        if len(edges) != 2:  # pragma: no cover - defensive geometry guard
            raise TemplateError("GEOMETRY_BUILD_FAILED", f"expected 2 end circular edges for chamfer, got {len(edges)}")
        part = bd.chamfer(edges, c)
    return part


def _build_bushing(p: Mapping[str, float]) -> Any:
    bd = _require_build123d()
    fd, ft, od, L, bd_ = p["flange_d"], p["flange_t"], p["od"], p["length"], p["bore_d"]
    zmin = (bd.Align.CENTER, bd.Align.CENTER, bd.Align.MIN)
    outer = bd.Cylinder(fd / 2.0, ft, align=zmin)
    outer += bd.Pos(0, 0, ft) * bd.Cylinder(od / 2.0, L - ft, align=zmin)
    tool = bd.Pos(0, 0, -1.0) * bd.Cylinder(bd_ / 2.0, L + 2.0, align=zmin)
    return outer - tool


def _build_standoff(p: Mapping[str, float]) -> Any:
    bd = _require_build123d()
    af, L, hd = p["af"], p["length"], p["hole_d"]
    hexagon = bd.RegularPolygon(af / math.sqrt(3.0), 6)  # 对边宽 = 2·R·cos(30°) = af
    prism = bd.extrude(hexagon, amount=L)
    tool = bd.Pos(0, 0, -1.0) * bd.Cylinder(hd / 2.0, L + 2.0, align=(bd.Align.CENTER, bd.Align.CENTER, bd.Align.MIN))
    return prism - tool


def _build_u_bracket(p: Mapping[str, float]) -> Any:
    bd = _require_build123d()
    W, D, H, t, hd, inset = p["width"], p["depth"], p["height"], p["thickness"], p["hole_d"], p["hole_inset"]
    a = (bd.Align.MIN, bd.Align.MIN, bd.Align.MIN)
    part = bd.Box(W, D, t, align=a)
    part += bd.Pos(0, 0, t) * bd.Box(t, D, H - t, align=a)
    part += bd.Pos(W - t, 0, t) * bd.Box(t, D, H - t, align=a)
    for y in (inset, D - inset):
        drill = bd.Pos(W / 2.0, y, H / 2.0) * bd.Cylinder(hd / 2.0, W + 2.0, rotation=(0, 90, 0))
        part -= drill
    return part


def _build_enclosure(p: Mapping[str, float]) -> Any:
    bd = _require_build123d()
    L, W, H, t = p["length"], p["width"], p["height"], p["wall"]
    lid_t, pd, ph, phd, inset = p["lid_t"], p["post_d"], p["post_h"], p["post_hole_d"], p["post_inset"]
    a = (bd.Align.MIN, bd.Align.MIN, bd.Align.MIN)
    zmin = (bd.Align.CENTER, bd.Align.CENTER, bd.Align.MIN)
    tray = bd.Box(L, W, H, align=a)
    tray -= bd.Pos(t, t, t) * bd.Box(L - 2.0 * t, W - 2.0 * t, H - t + 1.0, align=a)
    for cx in (inset, L - inset):
        for cy in (inset, W - inset):
            # 柱根向下多伸 0.5 mm 融入底板（底板上表面 z=t），不改变柱高方向的净增体积
            tray += bd.Pos(cx, cy, t - 0.5) * bd.Cylinder(pd / 2.0, ph + 0.5, align=zmin)
            if phd > 0:
                # 盲孔自柱顶向下到 z=t（底板顶面）为止，不切进底板
                tray -= bd.Pos(cx, cy, t) * bd.Cylinder(phd / 2.0, ph + 1.0, align=zmin)
    lid = bd.Pos(0, 0, H) * bd.Box(L, W, lid_t, align=a)
    return bd.Compound(children=[tray, lid])


def _build_ribbed(p: Mapping[str, float]) -> Any:
    bd = _require_build123d()
    L, W, t, hd, inset = p["length"], p["width"], p["thickness"], p["hole_d"], p["hole_inset"]
    Hg, g, gap = p["rib_height"], p["rib_thickness"], p["rib_gap"]
    a = (bd.Align.MIN, bd.Align.MIN, bd.Align.MIN)
    zmin = (bd.Align.CENTER, bd.Align.CENTER, bd.Align.MIN)
    plate = bd.Box(L, W, t, align=a)
    for x in (inset, L - inset):
        for y in (inset, W - inset):
            plate -= bd.Pos(x, y, -1.0) * bd.Cylinder(hd / 2.0, t + 2.0, align=zmin)
    part = plate
    # 三角筋：XZ 面内 (0,t)-(L,t)-(0,t+Hg)，沿 +Z 拉伸 g 后绕 X 转 90° 变成沿深度方向的板
    for yc in (W / 2.0 - gap / 2.0, W / 2.0 + gap / 2.0):
        tri = bd.Polygon((0.0, t), (L, t), (0.0, t + Hg))
        prism = bd.extrude(tri, amount=g)
        prism = bd.Rot(90, 0, 0) * prism  # (x, y, z) -> (x, -z, y)
        prism = bd.Pos(0, yc + g / 2.0, 0) * prism  # 厚度 g 在 y 向居中于 yc
        part += prism
    return part


def _build_pulley(p: Mapping[str, float]) -> Any:
    bd = _require_build123d()
    R = p["od"] / 2.0
    r = p["bore_d"] / 2.0
    W = p["width"]
    gd = p["groove_depth"]
    gw = _pulley_groove_width(p)
    with bd.BuildPart() as bp:
        with bd.BuildSketch(bd.Plane.XZ):
            with bd.BuildLine():
                bd.Polyline(
                    (r, 0.0),
                    (R, 0.0),
                    (R, W / 2.0 - gw / 2.0),
                    (R - gd, W / 2.0),
                    (R, W / 2.0 + gw / 2.0),
                    (R, W),
                    (r, W),
                    (r, 0.0),
                    close=True,
                )
            bd.make_face()
        bd.revolve(axis=bd.Axis.Z)
    return bp.part


def _build_tslot(p: Mapping[str, float]) -> Any:
    bd = _require_build123d()
    L, W, H = p["length"], p["width"], p["height"]
    nw, nh, sw, sh = p["neck_w"], p["neck_h"], p["slot_w"], p["slot_h"]
    block = bd.Box(L, W, H, align=(bd.Align.MIN, bd.Align.MIN, bd.Align.MIN))
    with bd.BuildPart() as bp:
        with bd.BuildSketch(bd.Plane.YZ.offset(-1.0)):  # 局部 x→世界 Y，局部 y→世界 Z，法向 +X，自 x=-1 起
            bd.Polygon(
                (-nw / 2.0, -1.0),
                (nw / 2.0, -1.0),
                (nw / 2.0, nh),
                (sw / 2.0, nh),
                (sw / 2.0, sh),
                (-sw / 2.0, sh),
                (-sw / 2.0, nh),
                (-nw / 2.0, nh),
            )
        bd.extrude(amount=L + 2.0, mode=bd.Mode.ADD)
    tool = bd.Pos(0, W / 2.0, 0) * bp.part
    return block - tool


def _build_heatsink(p: Mapping[str, float]) -> Any:
    bd = _require_build123d()
    L, W, t = p["length"], p["width"], p["base_t"]
    n, f, hf, pitch = int(p["fin_count"]), p["fin_t"], p["fin_h"], p["fin_pitch"]
    part = bd.Box(L, W, t, align=(bd.Align.MIN, bd.Align.MIN, bd.Align.MIN))
    total_y = (n - 1) * pitch + f
    y0 = (W - total_y) / 2.0
    for i in range(n):
        yc = y0 + f / 2.0 + i * pitch
        # 翅片根部向下多伸 0.5 mm 融入底板，净增高度仍为 hf
        fin = bd.Pos(0, yc, t - 0.5) * bd.Box(L, f, hf + 0.5, align=(bd.Align.MIN, bd.Align.CENTER, bd.Align.MIN))
        part += fin
    return part


def _build_pillow(p: Mapping[str, float]) -> Any:
    bd = _require_build123d()
    L, W, t = p["length"], p["width"], p["base_t"]
    R = p["housing_d"] / 2.0
    bw, embed, bd_, hd, inset = p["housing_w"], p["embed"], p["bore_d"], p["bolt_d"], p["bolt_inset"]
    zc = _pillow_center_z(p)
    zmin = (bd.Align.CENTER, bd.Align.CENTER, bd.Align.MIN)
    plate = bd.Box(L, W, t, align=(bd.Align.MIN, bd.Align.MIN, bd.Align.MIN))
    for x in (inset, L - inset):
        plate -= bd.Pos(x, W / 2.0, -1.0) * bd.Cylinder(hd / 2.0, t + 2.0, align=zmin)
    boss = bd.Pos(L / 2.0, W / 2.0, zc) * bd.Cylinder(R, bw, rotation=(90, 0, 0))
    part = plate + boss
    bore = bd.Pos(L / 2.0, W / 2.0, zc) * bd.Cylinder(bd_ / 2.0, bw + 2.0, rotation=(90, 0, 0))
    part -= bore
    return part


_BUILDERS: dict[str, Callable[[Mapping[str, float]], Any]] = {
    "shaft_stepped": _build_shaft,
    "bushing_flanged": _build_bushing,
    "spacer_standoff": _build_standoff,
    "u_bracket": _build_u_bracket,
    "enclosure_box": _build_enclosure,
    "ribbed_gusset_plate": _build_ribbed,
    "pulley_grooved": _build_pulley,
    "t_slot_block": _build_tslot,
    "heatsink_fin_base": _build_heatsink,
    "bearing_housing_pillow": _build_pillow,
}


# --------------------------------------------------------------------------- #
# 公开建模 / 测量 / 导出
# --------------------------------------------------------------------------- #
def _resolve(template_id: str, params: Mapping[str, Any] | None) -> dict[str, float | int]:
    t = get_template(template_id)
    if t is None:
        raise TemplateError("UNKNOWN_TEMPLATE", f"unknown template_id {template_id!r}", template_id=str(template_id))
    resolved, issues = validate_params(template_id, params)
    if issues or resolved is None:
        raise TemplateError("INVALID_PARAMETERS", f"{len(issues)} parameter issue(s) for template {template_id!r}", template_id=template_id, issues=issues)
    return resolved


def analytic_geometry(template_id: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Pure-math analytic bbox size / volume / solid count for validated params."""
    resolved = _resolve(template_id, params)
    bbox, vol, solids = _ANALYTIC[template_id](resolved)  # type: ignore[arg-type]
    return {
        "template_id": template_id,
        "params": dict(resolved),
        "bbox_size_mm": [float(x) for x in bbox],
        "volume_mm3": float(vol),
        "solid_count": int(solids),
    }


def _measure(shape: Any) -> dict[str, Any]:
    bb = shape.bounding_box()
    valid = shape.is_valid
    if callable(valid):  # pragma: no cover - older build123d property style
        valid = valid()
    return {
        "bbox_mm": {
            "min": [float(bb.min.X), float(bb.min.Y), float(bb.min.Z)],
            "max": [float(bb.max.X), float(bb.max.Y), float(bb.max.Z)],
            "size": [float(bb.size.X), float(bb.size.Y), float(bb.size.Z)],
        },
        "volume_mm3": float(shape.volume),
        "solid_count": len(shape.solids()),
        "is_valid": bool(valid),
    }


def build_shape(template_id: str, params: Mapping[str, Any] | None = None, *, check_analytic: bool = True) -> Any:
    """Build and return the real build123d shape; raises ``TemplateError`` on any problem."""
    resolved = _resolve(template_id, params)
    try:
        shape = _BUILDERS[template_id](resolved)  # type: ignore[arg-type]
    except TemplateError:
        raise
    except Exception as exc:  # noqa: BLE001 - 任何建模异常都转结构化错误，不向外抛
        raise TemplateError(
            "GEOMETRY_BUILD_FAILED",
            f"build123d failed to build template {template_id!r}: {type(exc).__name__}: {exc}",
            template_id=template_id,
        ) from None
    if check_analytic:
        _verify_geometry(template_id, resolved, shape)
    return shape


def _verify_geometry(template_id: str, resolved: Mapping[str, float | int], shape: Any) -> dict[str, Any]:
    m = _measure(shape)
    exp_bbox, exp_vol, exp_solids = _ANALYTIC[template_id](resolved)  # type: ignore[arg-type]
    if not m["is_valid"]:
        raise TemplateError("GEOMETRY_INVALID", f"template {template_id!r} built an invalid B-rep solid", template_id=template_id)
    if m["solid_count"] != exp_solids or m["solid_count"] != EXPECTED_SOLID_COUNT.get(template_id, exp_solids):
        raise TemplateError(
            "GEOMETRY_INVALID",
            f"template {template_id!r} produced {m['solid_count']} solid(s), expected {exp_solids}",
            template_id=template_id,
        )
    if not (m["volume_mm3"] > 0.0):
        raise TemplateError("GEOMETRY_INVALID", f"template {template_id!r} produced non-positive volume", template_id=template_id)
    bbox_err = max(abs(a - b) for a, b in zip(m["bbox_mm"]["size"], exp_bbox))
    vol_rel = abs(m["volume_mm3"] - exp_vol) / exp_vol if exp_vol > 0 else float("inf")
    if bbox_err > BBOX_TOLERANCE_MM or vol_rel > VOLUME_REL_TOLERANCE:
        raise TemplateError(
            "GEOMETRY_ANALYTIC_MISMATCH",
            f"template {template_id!r} measured geometry deviates from analytic model "
            f"(bbox max error {bbox_err:.6g} mm > {BBOX_TOLERANCE_MM} mm or volume rel error {vol_rel:.3g} > {VOLUME_REL_TOLERANCE})",
            template_id=template_id,
        )
    return m


def build_template(template_id: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Never-raising structured build: returns measured geometry or a structured error."""
    t = get_template(template_id)
    name = t["name"] if t is not None else None
    try:
        resolved = _resolve(template_id, params)
        shape = build_shape(template_id, resolved)
        m = _measure(shape)
        exp_bbox, exp_vol, exp_solids = _ANALYTIC[template_id](resolved)  # type: ignore[arg-type]
        bbox_err = max(abs(a - b) for a, b in zip(m["bbox_mm"]["size"], exp_bbox))
        vol_rel = abs(m["volume_mm3"] - exp_vol) / exp_vol if exp_vol > 0 else float("inf")
        return {
            "ok": True,
            "template_id": template_id,
            "name": name,
            "params": dict(resolved),
            "bbox_mm": m["bbox_mm"],
            "volume_mm3": m["volume_mm3"],
            "solid_count": m["solid_count"],
            "expected_solid_count": exp_solids,
            "is_valid": m["is_valid"],
            "analytic_bbox_size_mm": [float(x) for x in exp_bbox],
            "analytic_volume_mm3": float(exp_vol),
            "bbox_max_error_mm": float(bbox_err),
            "volume_rel_error": float(vol_rel),
        }
    except TemplateError as exc:
        out = exc.to_dict()
        out["template_id"] = template_id if exc.template_id is not None else template_id
        if name is not None:
            out["name"] = name
        return out
    except Exception as exc:  # noqa: BLE001 - 最后一层兜底，不抛未捕获异常
        return {
            "ok": False,
            "template_id": template_id,
            "error": {"code": "GEOMETRY_BUILD_FAILED", "message": f"{type(exc).__name__}: {exc}"},
        }


def export_step_bytes(template_id: str, params: Mapping[str, Any] | None = None) -> bytes:
    """Real STEP (ISO-10303-21) bytes from the freshly built template geometry."""
    bd = _require_build123d()
    shape = build_shape(template_id, params)
    buf = io.BytesIO()
    ok = bd.export_step(shape, buf, timestamp=_STEP_TIMESTAMP)
    data = buf.getvalue()
    if not ok or not data:  # pragma: no cover - defensive
        raise TemplateError("EXPORT_FAILED", f"STEP export failed for template {template_id!r}", template_id=template_id)
    return data


def export_stl_bytes(template_id: str, params: Mapping[str, Any] | None = None, *, tolerance: float = 0.05, angular_tolerance: float = 0.2) -> bytes:
    """Real binary STL bytes (build123d tessellation of the freshly built B-rep)."""
    bd = _require_build123d()
    shape = build_shape(template_id, params)
    with tempfile.TemporaryDirectory(prefix="ais-template-stl-") as td:
        path = Path(td) / "part.stl"
        ok = bd.export_stl(shape, path, tolerance=tolerance, angular_tolerance=angular_tolerance)
        if not ok or not path.is_file():  # pragma: no cover - defensive
            raise TemplateError("EXPORT_FAILED", f"STL export failed for template {template_id!r}", template_id=template_id)
        data = path.read_bytes()
    if not data:  # pragma: no cover - defensive
        raise TemplateError("EXPORT_FAILED", f"STL export produced empty bytes for template {template_id!r}", template_id=template_id)
    return data


__all__ = [
    "BBOX_TOLERANCE_MM",
    "VOLUME_REL_TOLERANCE",
    "TemplateError",
    "analytic_geometry",
    "build_shape",
    "build_template",
    "export_step_bytes",
    "export_stl_bytes",
]
