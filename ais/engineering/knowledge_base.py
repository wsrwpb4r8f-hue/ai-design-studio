"""工程规则知识库（选项 B 第三棒）：34 条可查、可筛、可机检的工程经验规则。

覆盖四大类：
  * ``fdm_3d_print``  FDM 3D 打印（最小壁厚、悬垂角、桥接跨度、水平孔收缩、卡扣间隙、
    层高、打印床尺寸、首层倒角防象脚、最小销柱、壁圈数）—— 10 条，全部可机检；
  * ``cnc_milling``   CNC 机加工（内角 R、深腔深宽比、深孔 L/D、最小壁厚、标准钻径、
    去毛刺倒角、螺纹有效深度、机床行程、装夹可达性）—— 9 条，8 条可机检；
  * ``sheet_metal``   钣金（最小折弯内半径、孔到折弯边距离、最小翻边高度、最小孔径与
    板厚比、最小折弯宽度、角部工艺缺口、一般公差、K 因子展开）—— 8 条，5 条可机检；
  * ``assembly_fit``  装配与配合（ISO 273 中等系列过孔、孔到边缘距离、FDM 打印配合
    单边间隙、滑动/过盈配合常识、锪平支承面、孔轴公差带）—— 7 条，3 条可机检。

合计 **34 条**，其中 **26 条可机检**（纯函数，输入几何指标/参数映射，返回结构化
「通过 / 触发 / 缺输入 / 输入非法 / 不适用」）。

⚠️ 口径声明：本库所有阈值均为**工程经验参考值**（行业公开制造指南与通用车间经验
的离线整理），不是标准条文或设计许用值；未联网逐条复核，实际以加工厂设备能力、
材料批号与正式标准原文为准。每条规则的 ``source_note`` 均写明来源类别与免责声明。

结构化字段（每条规则）::

    rule_id, category, severity(info|warn|critical), title, condition_summary,
    recommended_range, rationale, source_note, checkable, check_id,
    metric_keys, optional_metric_keys
"""

from __future__ import annotations

import copy
import math
from typing import Any, Callable, Iterable, Mapping

KB_SCHEMA_VERSION = "1.0"
KB_DISCLAIMER = (
    "本知识库为工程经验参考值（行业公开制造指南与通用车间经验的离线整理），"
    "不构成标准条文或设计许用值；未联网逐条复核，实际以加工厂设备能力、材料批号与正式标准原文为准。"
)

CATEGORY_LABELS: dict[str, str] = {
    "fdm_3d_print": "FDM 3D 打印",
    "cnc_milling": "CNC 机加工",
    "sheet_metal": "钣金",
    "assembly_fit": "装配与配合",
}
CATEGORIES: tuple[str, ...] = tuple(CATEGORY_LABELS)
CATEGORY_ALIASES: dict[str, str] = {
    "fdm": "fdm_3d_print",
    "fdm_3d_print": "fdm_3d_print",
    "fdm_3d_printing": "fdm_3d_print",
    "3d_print": "fdm_3d_print",
    "cnc": "cnc_milling",
    "cnc_milling": "cnc_milling",
    "cnc_machining": "cnc_milling",
    "machining": "cnc_milling",
    "sheet": "sheet_metal",
    "sheet_metal": "sheet_metal",
    "sheetmetal": "sheet_metal",
    "assembly": "assembly_fit",
    "assembly_fit": "assembly_fit",
    "fit": "assembly_fit",
}
SEVERITIES: tuple[str, ...] = ("info", "warn", "critical")

_SRC_FDM = "公开 FDM 设计/切片指南常见口径（Prusa Knowledge Base、PrusaSlicer 官方文档、Protolabs / Xometry 公开 3D 打印 DFM 指南）"
_SRC_CNC = "公开 CNC DFM 指南与车间通用经验（Protolabs / Xometry 公开 CNC 机加工设计指南、常见立铣刀/钻头/丝锥样本规格）"
_SRC_SHEET = "公开钣金 DFM 指南与折弯模具通用经验（Protolabs / Xometry 公开钣金设计指南、ISO 2768-m / GB/T 1804-m 一般公差口径）"
_SRC_FIT = "机械设计手册配合常识与公开标准数值口径（ISO 273 紧固件过孔中等系列、ISO 286-2 / GB/T 1800.2 公差带、ISO 2768-m / GB/T 1804-m）"
_SRC_TAIL = (
    "工程经验参考值，系离线整理的公开指南常见口径（未联网逐条复核）；"
    "实际以加工厂设备能力、材料批号与正式标准原文为准。"
)


def _src(prefix: str) -> str:
    return f"{prefix}；{_SRC_TAIL}"


class KnowledgeBaseFilterError(ValueError):
    """Raised for invalid filter/query arguments (unknown category, severity, rule_id)."""


# --------------------------------------------------------------------------- #
# 机检结果小工具
# --------------------------------------------------------------------------- #
def _outcome(
    state: str,
    message: str,
    *,
    observed: Mapping[str, Any] | None = None,
    threshold: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "state": state,  # triggered | pass | missing_input | invalid_input | not_applicable
        "message": message,
        "observed": dict(observed or {}),
        "threshold": dict(threshold or {}),
    }


def _get_num(metrics: Mapping[str, Any], key: str) -> tuple[float | None, dict[str, Any] | None]:
    """Return (value, early_outcome) — early_outcome is missing_input / invalid_input."""
    if key not in metrics or metrics[key] is None:
        return None, _outcome("missing_input", f"缺少输入指标 {key}")
    raw = metrics[key]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None, _outcome("invalid_input", f"输入指标 {key} 必须是有限数值（收到 {type(raw).__name__}）")
    val = float(raw)
    if not math.isfinite(val):
        return None, _outcome("invalid_input", f"输入指标 {key} 必须是有限数值（收到 {raw!r}）")
    return val, None


def _num(metrics: Mapping[str, Any], key: str, *extra_keys: str) -> tuple[dict[str, float] | None, dict[str, Any] | None]:
    vals: dict[str, float] = {}
    for k in (key, *extra_keys):
        v, err = _get_num(metrics, k)
        if err is not None:
            return None, err
        assert v is not None
        vals[k] = v
    return vals, None


def _pick(metrics: Mapping[str, Any], key: str) -> tuple[float | None, str | None]:
    """Optional metric: (value|None, 'missing'|'invalid'|None)."""
    if key not in metrics or metrics[key] is None:
        return None, "missing"
    raw = metrics[key]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None, "invalid"
    val = float(raw)
    if not math.isfinite(val):
        return None, "invalid"
    return val, None


def _bounds_checker(
    key: str,
    *,
    low: float | None = None,
    high: float | None = None,
    unit: str = "mm",
) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    def _check(metrics: Mapping[str, Any]) -> dict[str, Any]:
        vals, err = _num(metrics, key)
        if err is not None:
            return err
        assert vals is not None
        v = vals[key]
        obs = {key: v, "unit": unit}
        thr: dict[str, Any] = {}
        if low is not None:
            thr["low"] = low
        if high is not None:
            thr["high"] = high
        bad_low = low is not None and v < low
        bad_high = high is not None and v > high
        if bad_low or bad_high:
            rng = f"[{low if low is not None else '-∞'}, {high if high is not None else '+∞'}] {unit}"
            return _outcome("triggered", f"{key}={v:g} {unit} 超出建议范围 {rng}", observed=obs, threshold=thr)
        rng = f"[{low if low is not None else '-∞'}, {high if high is not None else '+∞'}] {unit}"
        return _outcome("pass", f"{key}={v:g} {unit} 在建议范围 {rng} 内", observed=obs, threshold=thr)

    return _check


def _ratio_upper_checker(num_key: str, den_key: str, max_ratio: float) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    def _check(metrics: Mapping[str, Any]) -> dict[str, Any]:
        vals, err = _num(metrics, num_key, den_key)
        if err is not None:
            return err
        assert vals is not None
        num, den = vals[num_key], vals[den_key]
        if den <= 0.0:
            return _outcome("invalid_input", f"{den_key} 必须 > 0（收到 {den:g}）", observed={num_key: num, den_key: den})
        ratio = num / den
        obs = {num_key: num, den_key: den, "ratio": ratio}
        thr = {"max_ratio": max_ratio}
        if ratio > max_ratio:
            return _outcome("triggered", f"{num_key}/{den_key} = {ratio:.3g} 超过建议上限 {max_ratio:g}", observed=obs, threshold=thr)
        return _outcome("pass", f"{num_key}/{den_key} = {ratio:.3g} ≤ {max_ratio:g}", observed=obs, threshold=thr)

    return _check


def _required_threshold_checker(
    metric_key: str,
    thickness_key: str,
    *,
    factor: float,
    radius_key: str | None = None,
) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    """Trigger when ``metric_key < factor*thickness (+ radius)``."""

    def _check(metrics: Mapping[str, Any]) -> dict[str, Any]:
        keys = [metric_key, thickness_key] + ([radius_key] if radius_key else [])
        vals, err = _num(metrics, keys[0], *keys[1:])
        if err is not None:
            return err
        assert vals is not None
        t = vals[thickness_key]
        if t <= 0.0:
            return _outcome("invalid_input", f"{thickness_key} 必须 > 0（收到 {t:g}）", observed={thickness_key: t})
        thr_val = factor * t + (vals[radius_key] if radius_key else 0.0)
        v = vals[metric_key]
        obs = dict(vals)
        obs["required_min"] = thr_val
        thr = {"required_min": thr_val, "factor": factor}
        if v < thr_val - 1e-9:
            return _outcome("triggered", f"{metric_key}={v:g} mm 小于建议最小值 {thr_val:.3g} mm（{factor:g}×{thickness_key}" + (" + bend_radius_mm" if radius_key else "") + "）", observed=obs, threshold=thr)
        return _outcome("pass", f"{metric_key}={v:g} mm ≥ 建议最小值 {thr_val:.3g} mm", observed=obs, threshold=thr)

    return _check


def _envelope_checker(limits: tuple[float, float, float]) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
    keys = ("bbox_x_mm", "bbox_y_mm", "bbox_z_mm")

    def _check(metrics: Mapping[str, Any]) -> dict[str, Any]:
        vals, err = _num(metrics, keys[0], *keys[1:])
        if err is not None:
            return err
        assert vals is not None
        over = [k for k, lim in zip(keys, limits) if vals[k] > lim]
        obs = dict(vals)
        thr = {"bbox_x_mm": limits[0], "bbox_y_mm": limits[1], "bbox_z_mm": limits[2]}
        if over:
            desc = "、".join(f"{k}={vals[k]:g}>{lim:g}" for k, lim in zip(keys, limits) if vals[k] > lim)
            return _outcome("triggered", f"包围盒超出参考行程：{desc} mm", observed=obs, threshold=thr)
        return _outcome("pass", "包围盒在参考行程内", observed=obs, threshold=thr)

    return _check


# --------------------------------------------------------------------------- #
# 各可机检规则的纯函数实现（check_id -> checker）
# --------------------------------------------------------------------------- #
def _check_cnc_corner_radius(m: Mapping[str, Any]) -> dict[str, Any]:
    vals, err = _num(m, "internal_corner_radius_mm")
    if err is not None:
        return err
    assert vals is not None
    r = vals["internal_corner_radius_mm"]
    depth, depth_state = _pick(m, "pocket_depth_mm")
    threshold = 3.0
    detail = "常规下限 3.0 mm（Ø6 立铣刀半径）"
    if depth_state == "invalid":
        return _outcome("invalid_input", "输入指标 pocket_depth_mm 必须是有限数值")
    if depth is not None:
        if depth <= 0.0:
            return _outcome("invalid_input", f"pocket_depth_mm 必须 > 0（收到 {depth:g}）", observed={"internal_corner_radius_mm": r, "pocket_depth_mm": depth})
        deep_rule = depth / 6.0
        threshold = max(threshold, deep_rule)
        detail = f"max(3.0, 腔深/6 = {deep_rule:.3g}) = {threshold:.3g} mm"
    obs = {"internal_corner_radius_mm": r}
    if depth is not None:
        obs["pocket_depth_mm"] = depth
    thr = {"min_internal_corner_radius_mm": threshold}
    if r < threshold - 1e-9:
        return _outcome("triggered", f"内角半径 {r:g} mm 小于建议下限 {threshold:.3g} mm（{detail}）", observed=obs, threshold=thr)
    return _outcome("pass", f"内角半径 {r:g} mm ≥ 建议下限 {threshold:.3g} mm", observed=obs, threshold=thr)


def _check_standard_drill(m: Mapping[str, Any]) -> dict[str, Any]:
    vals, err = _num(m, "hole_diameter_mm")
    if err is not None:
        return err
    assert vals is not None
    d = vals["hole_diameter_mm"]
    nearest = min(STANDARD_DRILL_DIAMETERS_MM, key=lambda x: abs(x - d))
    obs = {"hole_diameter_mm": d, "nearest_standard_mm": nearest}
    thr = {"standard_diameters_mm": list(STANDARD_DRILL_DIAMETERS_MM), "tolerance_mm": 0.06}
    if abs(d - nearest) > 0.06:
        return _outcome("triggered", f"孔径 {d:g} mm 非标准钻径（最接近 {nearest:g} mm，差 {abs(d - nearest):.3g} mm）；非标孔需铰刀/精加工或改标准钻径", observed=obs, threshold=thr)
    return _outcome("pass", f"孔径 {d:g} mm 接近标准钻径 {nearest:g} mm", observed=obs, threshold=thr)


def _check_iso273_clearance(m: Mapping[str, Any]) -> dict[str, Any]:
    vals, err = _num(m, "fastener_nominal_d_mm", "clearance_hole_d_mm")
    if err is not None:
        return err
    assert vals is not None
    nominal = vals["fastener_nominal_d_mm"]
    hole = vals["clearance_hole_d_mm"]
    # 匹配表内最近的公称直径（容差 0.05 mm）
    table_key = None
    for k in ISO273_MEDIUM_CLEARANCE_HOLE_MM:
        if abs(k - nominal) <= 0.05:
            table_key = k
            break
    if table_key is None:
        return _outcome(
            "not_applicable",
            f"公称直径 {nominal:g} mm 不在内置 ISO 273 中等系列表（M2–M20 常用档）内，请查标准原文",
            observed={"fastener_nominal_d_mm": nominal, "clearance_hole_d_mm": hole},
        )
    rec = ISO273_MEDIUM_CLEARANCE_HOLE_MM[table_key]
    obs = {"fastener_nominal_d_mm": nominal, "clearance_hole_d_mm": hole, "iso273_medium_mm": rec}
    thr = {"iso273_medium_mm": rec}
    if hole < rec - 1e-6:
        return _outcome("triggered", f"过孔 Ø{hole:g} 小于 ISO 273 中等系列推荐值 Ø{rec:g}（公称 {nominal:g} mm）", observed=obs, threshold=thr)
    return _outcome("pass", f"过孔 Ø{hole:g} ≥ ISO 273 中等系列推荐值 Ø{rec:g}", observed=obs, threshold=thr)


def _check_edge_distance(m: Mapping[str, Any]) -> dict[str, Any]:
    vals, err = _num(m, "hole_center_to_edge_mm", "hole_diameter_mm")
    if err is not None:
        return err
    assert vals is not None
    edge = vals["hole_center_to_edge_mm"]
    d = vals["hole_diameter_mm"]
    if d <= 0.0:
        return _outcome("invalid_input", f"hole_diameter_mm 必须 > 0（收到 {d:g}）")
    required = 1.5 * d
    obs = {"hole_center_to_edge_mm": edge, "hole_diameter_mm": d, "required_min_mm": required}
    thr = {"min_edge_distance_mm": required, "factor": 1.5}
    if edge < required - 1e-9:
        return _outcome("triggered", f"孔心距边 {edge:g} mm < 1.5×孔径 {required:g} mm（推荐 ≥2×孔径）", observed=obs, threshold=thr)
    return _outcome("pass", f"孔心距边 {edge:g} mm ≥ 1.5×孔径 {required:g} mm", observed=obs, threshold=thr)


# 常用标准钻径系列（mm，公制麻花钻/铰刀常见名义尺寸）
STANDARD_DRILL_DIAMETERS_MM: tuple[float, ...] = (
    1.0, 1.2, 1.5, 1.6, 2.0, 2.5, 3.0, 3.2, 3.3, 3.5, 4.0, 4.2, 4.5, 5.0, 5.5, 6.0, 6.5, 6.8, 7.0,
    7.5, 8.0, 8.5, 9.0, 10.0, 10.5, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0, 18.0, 20.0, 22.0, 24.0, 25.0,
    28.0, 30.0, 32.0,
)

# ISO 273 紧固件过孔「中等系列」（mm）常用公称直径档
ISO273_MEDIUM_CLEARANCE_HOLE_MM: dict[float, float] = {
    2.0: 2.4,
    2.5: 2.9,
    3.0: 3.4,
    4.0: 4.5,
    5.0: 5.5,
    6.0: 6.6,
    8.0: 9.0,
    10.0: 11.0,
    12.0: 13.5,
    16.0: 17.5,
    20.0: 22.0,
}

# FDM 常见桌面机成型空间参考（220×220×250 mm）
FDM_DESKTOP_ENVELOPE_MM: tuple[float, float, float] = (220.0, 220.0, 250.0)
# 小型三轴 CNC 参考行程（500×400×200 mm，与 advisor.CNC_REFERENCE_ENVELOPE_MM 一致）
CNC_REFERENCE_ENVELOPE_MM: tuple[float, float, float] = (500.0, 400.0, 200.0)


CHECKERS: dict[str, Callable[[Mapping[str, Any]], dict[str, Any]]] = {
    # FDM
    "chk_fdm_min_wall_thickness": _bounds_checker("wall_thickness_mm", low=0.8),
    "chk_fdm_overhang_angle": _bounds_checker("overhang_angle_deg", high=45.0, unit="deg"),
    "chk_fdm_bridge_span": _bounds_checker("bridge_span_mm", high=15.0),
    "chk_fdm_horizontal_hole": _bounds_checker("horizontal_hole_diameter_mm", low=3.0),
    "chk_fdm_snap_fit_clearance": _bounds_checker("snap_fit_clearance_mm", low=0.2, high=0.5),
    "chk_fdm_layer_height": _bounds_checker("layer_height_mm", low=0.05, high=0.28),
    "chk_fdm_build_volume": _envelope_checker(FDM_DESKTOP_ENVELOPE_MM),
    "chk_fdm_elephant_foot_chamfer": _bounds_checker("first_layer_chamfer_mm", low=0.2),
    "chk_fdm_min_pin_diameter": _bounds_checker("smallest_pin_diameter_mm", low=1.0),
    "chk_fdm_perimeter_count": _bounds_checker("perimeter_count", low=2.0, unit="圈"),
    # CNC
    "chk_cnc_internal_corner_radius": _check_cnc_corner_radius,
    "chk_cnc_pocket_depth_ratio": _ratio_upper_checker("pocket_depth_mm", "pocket_min_width_mm", 4.0),
    "chk_cnc_deep_hole_ld": _ratio_upper_checker("hole_depth_mm", "hole_diameter_mm", 4.0),
    "chk_cnc_min_wall_thickness": _bounds_checker("wall_thickness_mm", low=1.0),
    "chk_cnc_standard_drill_size": _check_standard_drill,
    "chk_cnc_edge_chamfer": _bounds_checker("edge_chamfer_mm", low=0.2),
    "chk_cnc_thread_depth": _required_threshold_checker("thread_depth_mm", "thread_nominal_d_mm", factor=1.5),
    "chk_cnc_machine_envelope": _envelope_checker(CNC_REFERENCE_ENVELOPE_MM),
    # Sheet metal
    "chk_sheet_bend_radius": _required_threshold_checker("bend_radius_mm", "sheet_thickness_mm", factor=1.0),
    "chk_sheet_hole_to_bend": _required_threshold_checker("hole_to_bend_distance_mm", "sheet_thickness_mm", factor=2.5, radius_key="bend_radius_mm"),
    "chk_sheet_flange_height": _required_threshold_checker("flange_height_mm", "sheet_thickness_mm", factor=2.5, radius_key="bend_radius_mm"),
    "chk_sheet_min_hole_diameter": _required_threshold_checker("hole_diameter_mm", "sheet_thickness_mm", factor=1.0),
    "chk_sheet_bend_width": _required_threshold_checker("flange_width_mm", "sheet_thickness_mm", factor=4.0),
    # Assembly & fit
    "chk_fit_iso273_clearance": _check_iso273_clearance,
    "chk_fit_edge_distance": _check_edge_distance,
    "chk_fit_printed_clearance": _bounds_checker("printed_clearance_per_side_mm", low=0.1, high=0.6),
}


def _rule(
    rule_id: str,
    category: str,
    severity: str,
    title: str,
    condition_summary: str,
    recommended_range: str,
    rationale: str,
    source_note: str,
    *,
    check_id: str | None = None,
    metric_keys: Iterable[str] = (),
    optional_metric_keys: Iterable[str] = (),
) -> dict[str, Any]:
    keys = list(metric_keys)
    opt = list(optional_metric_keys)
    checkable = check_id is not None
    if checkable:
        if check_id not in CHECKERS:  # pragma: no cover - 编程守护
            raise ValueError(f"unknown check_id {check_id!r}")
        if not keys:  # pragma: no cover - 编程守护
            raise ValueError(f"checkable rule {rule_id!r} needs metric_keys")
    return {
        "rule_id": rule_id,
        "category": category,
        "severity": severity,
        "title": title,
        "condition_summary": condition_summary,
        "recommended_range": recommended_range,
        "rationale": rationale,
        "source_note": source_note,
        "checkable": checkable,
        "check_id": check_id,
        "metric_keys": keys,
        "optional_metric_keys": opt,
    }


# --------------------------------------------------------------------------- #
# 规则库（34 条）
# --------------------------------------------------------------------------- #
RULES: list[dict[str, Any]] = [
    # ----------------------------- FDM 3D 打印 (10) -----------------------------
    _rule(
        "fdm_min_wall_thickness",
        "fdm_3d_print",
        "warn",
        "FDM 最小壁厚：≥0.8 mm 可打印，≥1.2 mm 推荐",
        "量测最小壁厚 wall_thickness_mm < 0.8 mm 时触发（0.4 mm 喷嘴 2 圈线宽）。",
        "≥0.8 mm 可打印；≥1.2 mm 推荐（0.4 mm 喷嘴 2–3 圈线宽）；承力件建议 ≥1.6–2.4 mm。",
        "壁厚小于两圈线宽时切片机会被迫走单圈或留缝，强度与密封性骤降；三圈线宽可覆盖绝大多数桌面 FDM 喷嘴。",
        _src(_SRC_FDM),
        check_id="chk_fdm_min_wall_thickness",
        metric_keys=["wall_thickness_mm"],
    ),
    _rule(
        "fdm_overhang_angle",
        "fdm_3d_print",
        "warn",
        "FDM 悬垂角：自竖直方向 >45° 需支撑或重设计",
        "悬垂面与竖直方向夹角 overhang_angle_deg > 45° 时触发（0° = 竖直壁，90° = 水平顶面）。",
        "≤45° 无需支撑；45°–60° 视材料/冷却可勉强成型；>45° 建议加支撑、倒角或改打印方向。",
        "逐层堆叠缺少下方支承时，超过约 45° 的悬垂外层会下塌、拉丝；常见经验上限即 45°。",
        _src(_SRC_FDM),
        check_id="chk_fdm_overhang_angle",
        metric_keys=["overhang_angle_deg"],
    ),
    _rule(
        "fdm_bridge_span",
        "fdm_3d_print",
        "warn",
        "FDM 桥接跨度：≤15 mm 无需支撑",
        "两端有支承的水平桥接跨度 bridge_span_mm > 15 mm 时触发。",
        "≤10 mm 稳定；≤15 mm 可接受（调低风速/提高挤出）；>15 mm 建议加支撑、改拱形或分段。",
        "桥接段靠熔丝张力搭接，跨度越大中部下垂越明显；0.4 mm 喷嘴常见可接受上限约 10–15 mm。",
        _src(_SRC_FDM),
        check_id="chk_fdm_bridge_span",
        metric_keys=["bridge_span_mm"],
    ),
    _rule(
        "fdm_horizontal_hole_shrinkage",
        "fdm_3d_print",
        "info",
        "FDM 水平小孔缩孔：名义直径 <3 mm 需补偿",
        "轴线平行于打印床的水平孔直径 horizontal_hole_diameter_mm < 3.0 mm 时触发提示。",
        "小孔（<3 mm）可设计预补 +0.2–0.4 mm（或切片孔补偿）；关键配合孔打印后铰孔/钻孔；≥3 mm 缩孔相对影响减小。",
        "水平孔由逐层圆弧堆叠形成，顶部易下垂成椭圆且整体偏小；小孔相对误差最大，直接影响 M3 等紧固件穿孔。",
        _src(_SRC_FDM),
        check_id="chk_fdm_horizontal_hole",
        metric_keys=["horizontal_hole_diameter_mm"],
    ),
    _rule(
        "fdm_snap_fit_clearance",
        "fdm_3d_print",
        "warn",
        "FDM 卡扣/装配单边间隙：0.2–0.5 mm",
        "卡扣或配合面单边间隙 snap_fit_clearance_mm 不在 [0.2, 0.5] mm 内时触发。",
        "单边间隙 0.2–0.5 mm（按打印机精度与材料收缩试打校准）；紧配 0.15–0.2 mm，易装拆取 0.3–0.5 mm。",
        "FDM 尺寸偏差通常 ±0.1–0.3 mm 且首层外扩；间隙过小装不进，过大卡扣失去预紧。",
        _src(_SRC_FDM),
        check_id="chk_fdm_snap_fit_clearance",
        metric_keys=["snap_fit_clearance_mm"],
    ),
    _rule(
        "fdm_layer_height",
        "fdm_3d_print",
        "info",
        "FDM 层高：0.4 mm 喷嘴常用 0.12–0.2 mm",
        "层高 layer_height_mm 超出 [0.05, 0.28] mm（0.4 mm 喷嘴口径）时触发。",
        "0.4 mm 喷嘴常用 0.12–0.2 mm；最大约 0.28 mm（约 0.7×喷嘴直径）；细节件 0.08–0.12 mm。",
        "层高过大会牺牲曲面/斜面质量并降低层间结合，过小则打印时间成倍增加且易堵塞；约 0.25–0.5×喷嘴直径是质量与效率平衡区。",
        _src(_SRC_FDM),
        check_id="chk_fdm_layer_height",
        metric_keys=["layer_height_mm"],
    ),
    _rule(
        "fdm_build_volume_fit",
        "fdm_3d_print",
        "critical",
        "FDM 打印床包络：≤220×220×250 mm（桌面机参考）",
        "零件包围盒 bbox_x_mm / bbox_y_mm / bbox_z_mm 任一超过 220×220×250 mm 参考成型空间时触发。",
        "≤220×220×250 mm（常见桌面机参考，未计 skirt/brim，建议再留 10–20 mm 边距）；超限需分件、改方向或换机。",
        "超出成型空间的零件无法一次打印；即使标称尺寸刚好，裙边/热床边距也会导致碰撞。",
        _src(_SRC_FDM),
        check_id="chk_fdm_build_volume",
        metric_keys=["bbox_x_mm", "bbox_y_mm", "bbox_z_mm"],
    ),
    _rule(
        "fdm_elephant_foot_chamfer",
        "fdm_3d_print",
        "info",
        "FDM 首层防象脚：底面外缘加 0.2–0.5 mm 倒角",
        "首层外缘倒角 first_layer_chamfer_mm < 0.2 mm 时触发提示（需要平底贴合的零件）。",
        "底面外缘 0.2–0.5 mm × 45° 倒角（或在切片中启用象脚补偿 0.1–0.3 mm）。",
        "首层挤出被热床压扁向外鼓出形成象脚，使底面尺寸偏大、装配插入困难；小倒角可让出鼓边。",
        _src(_SRC_FDM),
        check_id="chk_fdm_elephant_foot_chamfer",
        metric_keys=["first_layer_chamfer_mm"],
    ),
    _rule(
        "fdm_min_pin_diameter",
        "fdm_3d_print",
        "warn",
        "FDM 最小销柱/凸台直径：≥1.0 mm（推荐 ≥1.6 mm）",
        "最小销柱或细凸台直径 smallest_pin_diameter_mm < 1.0 mm 时触发。",
        "≥1.6 mm 推荐（约 4 线宽）；1.0–1.6 mm 仅作非承力小特征；<1.0 mm 强度与尺寸难保证。",
        "过细的柱/筋在 0.4 mm 喷嘴下无法形成完整内外圈，切片后极易断裂或缺失。",
        _src(_SRC_FDM),
        check_id="chk_fdm_min_pin_diameter",
        metric_keys=["smallest_pin_diameter_mm"],
    ),
    _rule(
        "fdm_perimeter_count",
        "fdm_3d_print",
        "info",
        "FDM 壁圈数：功能件建议 ≥3 圈（≥2 圈为底线）",
        "壁圈数 perimeter_count < 2 时触发（功能件建议 ≥3 圈）。",
        "功能件 ≥3 圈（0.4 mm 喷嘴约 1.2 mm 壁）；外观/轻载件 ≥2 圈；填充 20–40%。",
        "外壳由壁圈构成主要承力路径；只有 1 圈时层间与壁间连接薄弱，拧螺丝或受力易裂。",
        _src(_SRC_FDM),
        check_id="chk_fdm_perimeter_count",
        metric_keys=["perimeter_count"],
    ),
    # ------------------------------ CNC 机加工 (9) ------------------------------
    _rule(
        "cnc_internal_corner_radius",
        "cnc_milling",
        "critical",
        "CNC 内角圆角：≥3 mm（Ø6 立铣刀半径），深腔 ≥ 腔深/6",
        "内角半径 internal_corner_radius_mm < 3.0 mm，或提供了 pocket_depth_mm 时 < 腔深/6，即触发。",
        "常规内角 R ≥ 3.0 mm（Ø6 立铣刀半径）；深腔建议 R ≥ 腔深/6；更小内角需清角/电火花，成本上升。",
        "立铣刀是圆柱刀具，无法加工出比刀具半径更尖的内直角；圆角过小要么做不出，要么留下大量手工清角。",
        _src(_SRC_CNC),
        check_id="chk_cnc_internal_corner_radius",
        metric_keys=["internal_corner_radius_mm"],
        optional_metric_keys=["pocket_depth_mm"],
    ),
    _rule(
        "cnc_pocket_depth_to_width_ratio",
        "cnc_milling",
        "warn",
        "CNC 深腔深宽比：≤4 为宜",
        "腔深 / 最小开口宽（pocket_depth_mm / pocket_min_width_mm）> 4 时触发。",
        "深宽比 ≤4；>4 需加长刀、分段或粗精分开，>6 很难且成本高；也可改开口或分体设计。",
        "刀具悬伸越长刚性越差，深窄腔内排屑和冷却困难，易振刀、断刀、表面质量差。",
        _src(_SRC_CNC),
        check_id="chk_cnc_pocket_depth_ratio",
        metric_keys=["pocket_depth_mm", "pocket_min_width_mm"],
    ),
    _rule(
        "cnc_deep_hole_ld_ratio",
        "cnc_milling",
        "warn",
        "CNC 深孔长径比：L/D ≤4",
        "孔深 / 孔径（hole_depth_mm / hole_diameter_mm）> 4 时触发（与工程顾问 CNC_DEEP_HOLE_RATIO 一致）。",
        "L/D ≤4 常规钻削；>4 需啄钻（peck drilling）/高压排屑，>10 需枪钻或专用工艺。",
        "深孔排屑与散热困难，钻头易偏斜（走偏）、折断；直径越小越明显。",
        _src(_SRC_CNC),
        check_id="chk_cnc_deep_hole_ld",
        metric_keys=["hole_depth_mm", "hole_diameter_mm"],
    ),
    _rule(
        "cnc_min_wall_thickness",
        "cnc_milling",
        "critical",
        "CNC 最小壁厚：金属 ≥1.0 mm，塑料 ≥1.5 mm",
        "壁厚 wall_thickness_mm < 1.0 mm 时触发。",
        "金属 ≥1.0 mm（铝常取 1.0–1.5 mm，钢/不锈钢 1.0–2.0 mm）；工程塑料 ≥1.5 mm；高壁件再放大。",
        "薄壁在夹紧力、切削力和残余应力下易变形、振刀甚至破裂；装夹与走刀都会把薄壁压弯。",
        _src(_SRC_CNC),
        check_id="chk_cnc_min_wall_thickness",
        metric_keys=["wall_thickness_mm"],
    ),
    _rule(
        "cnc_standard_drill_size",
        "cnc_milling",
        "info",
        "CNC 孔径优先选标准钻径系列",
        "孔径 hole_diameter_mm 与内置标准钻径系列最近值相差 >0.06 mm 时触发提示。",
        "优先标准麻花钻/铰刀名义孔径（如 Ø1.5, 2, 2.5, 3, 3.2, 3.3, 3.5, 4, 4.5, 5, 5.5, 6, 6.5, 6.8, 7, 8, 8.5, 9, 10, 11, 12…）；非标孔需铰削或精加工增本。",
        "标准钻头/铰刀是现货且可直接加工；非标直径需额外铰刀、插补或磨刀，增加工时与成本。",
        _src(_SRC_CNC),
        check_id="chk_cnc_standard_drill_size",
        metric_keys=["hole_diameter_mm"],
    ),
    _rule(
        "cnc_edge_chamfer_deburr",
        "cnc_milling",
        "info",
        "CNC 外露棱边/孔口倒角去毛刺：0.2–0.5 mm",
        "棱边倒角 edge_chamfer_mm < 0.2 mm 时触发提示。",
        "外露棱边与孔口 0.2–0.5 mm × 45° 倒角去毛刺；锐边易割手、易磕碰掉漆。",
        "机加工后棱边必然有毛刺；统一小倒角是最经济可靠的去毛刺方式，也便于装配导入。",
        _src(_SRC_CNC),
        check_id="chk_cnc_edge_chamfer",
        metric_keys=["edge_chamfer_mm"],
    ),
    _rule(
        "cnc_thread_engagement_depth",
        "cnc_milling",
        "warn",
        "CNC 盲孔螺纹有效深度：≥1.5×公称直径",
        "有效螺纹深度 thread_depth_mm < 1.5 × thread_nominal_d_mm 时触发。",
        "盲孔有效螺纹深度 ≥1.5×公称直径（铝建议 1.5–2×，钢 1.0–1.5×）；底孔钻深再加深约 0.5–1×d 容纳丝锥导入段。",
        "螺纹靠前几扣受力，过浅时牙数不足易滑牙；铝等低强度材料需要更长啮合。",
        _src(_SRC_CNC),
        check_id="chk_cnc_thread_depth",
        metric_keys=["thread_depth_mm", "thread_nominal_d_mm"],
    ),
    _rule(
        "cnc_machine_envelope",
        "cnc_milling",
        "warn",
        "CNC 机床行程包络：≤500×400×200 mm（小型三轴参考）",
        "包围盒 bbox_x_mm / bbox_y_mm / bbox_z_mm 任一超过 500×400×200 mm 参考行程时触发。",
        "≤500×400×200 mm（小型三轴参考行程，未计夹具与刀具长度）；超限需更大机床或分件。",
        "零件超出机床行程无法装夹加工；即使刚好放入，还需给刀具/夹具留余量。",
        _src(_SRC_CNC),
        check_id="chk_cnc_machine_envelope",
        metric_keys=["bbox_x_mm", "bbox_y_mm", "bbox_z_mm"],
    ),
    _rule(
        "cnc_setup_and_accessibility",
        "cnc_milling",
        "info",
        "CNC 装夹次数与刀具可达性",
        "零件需加工的方向超过 2–3 个，或存在深窄腔/背面特征、内凹侧面时，需评估装夹次数与刀具可达性。",
        "尽量把孔/腔/槽集中在 1–2 个加工方向；每增加一次装夹通常增加约 15–30% 工时与定位误差（经验值）；必要时用 5 轴或分体结构。",
        "三轴机床每次装夹只能加工朝上的一面；多面装夹带来重复定位误差与工时，内凹侧壁可能根本进不了刀。",
        _src(_SRC_CNC),
    ),
    # -------------------------------- 钣金 (8) --------------------------------
    _rule(
        "sheet_min_bend_radius",
        "sheet_metal",
        "critical",
        "钣金最小折弯内半径：≥1.0×板厚",
        "折弯内半径 bend_radius_mm < 1.0 × sheet_thickness_mm 时触发。",
        "折弯内半径 ≥1.0×板厚（低碳钢）；铝/不锈钢/硬态材料建议 1.5–2×板厚；以折弯机模具上模 R 为准。",
        "内半径小于板厚时折弯曲外侧拉伸过大易开裂，尤其铝合金和硬态不锈钢；模具 R 也通常不小于板厚。",
        _src(_SRC_SHEET),
        check_id="chk_sheet_bend_radius",
        metric_keys=["bend_radius_mm", "sheet_thickness_mm"],
    ),
    _rule(
        "sheet_hole_to_bend_distance",
        "sheet_metal",
        "warn",
        "钣金孔到折弯线距离：≥2.5×板厚 + 折弯内半径",
        "孔边到折弯线距离 hole_to_bend_distance_mm < 2.5×板厚 + bend_radius_mm 时触发。",
        "孔边到折弯线距离 ≥2.5×板厚 + 折弯内半径 R（孔心距折弯线还需再加孔半径）；不足时孔会被折弯拉成椭圆或撕裂。",
        "折弯时折弯圆角附近材料发生拉伸/挤压变形，孔落在变形区会被拉长甚至开裂；2.5t+R 是常见经验安全距。",
        _src(_SRC_SHEET),
        check_id="chk_sheet_hole_to_bend",
        metric_keys=["hole_to_bend_distance_mm", "sheet_thickness_mm", "bend_radius_mm"],
    ),
    _rule(
        "sheet_min_flange_height",
        "sheet_metal",
        "warn",
        "钣金最小翻边高度：≥2.5×板厚 + 折弯内半径",
        "翻边高度 flange_height_mm < 2.5×板厚 + bend_radius_mm 时触发。",
        "翻边/折边高度（外缘到折弯外切线）≥2.5×板厚 + 折弯内半径 R；过短时折弯机无法夹持或折不出完整圆角。",
        "折弯需要上下模夹持并形成圆弧，翻边过短（<约 2.5t+R）时端部在圆角区，无法成形。",
        _src(_SRC_SHEET),
        check_id="chk_sheet_flange_height",
        metric_keys=["flange_height_mm", "sheet_thickness_mm", "bend_radius_mm"],
    ),
    _rule(
        "sheet_min_hole_diameter",
        "sheet_metal",
        "warn",
        "钣金最小孔径：≥1.0×板厚",
        "孔径 hole_diameter_mm < 1.0 × sheet_thickness_mm 时触发。",
        "冲孔/钻孔最小孔径 ≥1.0×板厚（激光/水刀可到约 0.5×板厚，但小孔挂渣与锥度明显）；过小改冲压/激光或增大孔径。",
        "冲头直径小于板厚时冲裁力集中、冲头易断且毛刺大；钻削小深孔也易偏斜。",
        _src(_SRC_SHEET),
        check_id="chk_sheet_min_hole_diameter",
        metric_keys=["hole_diameter_mm", "sheet_thickness_mm"],
    ),
    _rule(
        "sheet_min_bend_width_tooling",
        "sheet_metal",
        "info",
        "钣金最小折弯短边宽度：≥4×板厚",
        "折弯短边宽度 flange_width_mm < 4.0 × sheet_thickness_mm 时触发提示。",
        "折弯短边宽度（垂直于折弯线）≥4×板厚，避免上下模/V 模干涉；具体以模具 V 槽宽为准。",
        "折弯时上模与下模 V 槽需要让位空间，太短的边会顶到模具而无法折下或尺寸不准。",
        _src(_SRC_SHEET),
        check_id="chk_sheet_bend_width",
        metric_keys=["flange_width_mm", "sheet_thickness_mm"],
    ),
    _rule(
        "sheet_bend_relief_corners",
        "sheet_metal",
        "info",
        "钣金相邻折边角部需工艺缺口/释放槽",
        "两条相邻边都需要折弯（盒体/槽形件）时，角部必须评估工艺缺口或折弯释放槽。",
        "转角处开释放槽 ≥1×板厚（宽）并留出折弯圆角让位；或把相邻边改为拼接/焊接；无释放槽时角部会撕裂或堆料干涉。",
        "相邻折弯在角部材料同时受拉压，没有让位就会撕裂或两折边互相顶撞；常见做法是开角部缺口。",
        _src(_SRC_SHEET),
    ),
    _rule(
        "sheet_general_tolerance",
        "sheet_metal",
        "info",
        "钣金一般公差（未注公差）：ISO 2768-m / GB/T 1804-m 口径",
        "图纸未单独标注公差时，钣金线性尺寸与折弯角度按一般公差控制。",
        "线性：0.5–6 mm ±0.1；>6–30 ±0.2；>30–120 ±0.3；>120–400 ±0.5 mm；折弯角度常见 ±0.5–1°（以加工厂为准）。",
        "激光切割/折弯的一致性有限，未注公差用国际通用 m 级即可覆盖多数钣金件；配合位应单独标注更严公差。",
        _src(_SRC_SHEET),
    ),
    _rule(
        "sheet_k_factor_bend_allowance",
        "sheet_metal",
        "info",
        "钣金展开料计算：K 因子 0.33–0.5 与折弯补偿",
        "需要计算折弯展开长度/展开图时，必须采用与材料、模具和 R/t 对应的 K 因子。",
        "K 因子常见 0.33–0.5（冷轧钢/铝约 0.4–0.44，硬材料约 0.33–0.4）；折弯展开余量 BA = θ(rad)·(R + K·t)，以折弯机模具实测修正为准。",
        "中性层位置随 R/t 与材料变化；K 因子取值直接决定展开料长度，取错会导致折弯后尺寸整体偏差。",
        _src(_SRC_SHEET),
    ),
    # ------------------------------ 装配与配合 (7) ------------------------------
    _rule(
        "fit_iso273_clearance_hole",
        "assembly_fit",
        "warn",
        "紧固件过孔：≥ ISO 273 中等系列推荐孔径",
        "clearance_hole_d_mm < ISO 273 中等系列对应值（如 M3→3.4、M4→4.5、M5→5.5、M6→6.6、M8→9.0、M10→11.0、M12→13.5）时触发。",
        "按 ISO 273 中等系列：M2→2.4、M2.5→2.9、M3→3.4、M4→4.5、M5→5.5、M6→6.6、M8→9.0、M10→11.0、M12→13.5、M16→17.5、M20→22.0 mm（过孔过小装不进或需强行扩孔）。",
        "过孔的作用是包容螺纹件的位置度误差与孔距偏差；小于中等系列时螺栓常需锤入或被迫扩孔，失去装配余量。",
        _src(_SRC_FIT),
        check_id="chk_fit_iso273_clearance",
        metric_keys=["fastener_nominal_d_mm", "clearance_hole_d_mm"],
    ),
    _rule(
        "fit_edge_distance_min",
        "assembly_fit",
        "warn",
        "紧固件孔到边缘最小距离：≥1.5×孔径（推荐 2×）",
        "孔心到零件边缘距离 hole_center_to_edge_mm < 1.5 × hole_diameter_mm 时触发。",
        "孔心到边缘 ≥1.5×孔径（推荐 2×孔径；塑料/FDM 件建议 ≥2×孔径，必要时加凸台或垫圈）。",
        "孔边到零件外缘材料过薄时，拧紧预紧力或冲击会在边缘撕裂/鼓包（bearing/shear-out 失效）。",
        _src(_SRC_FIT),
        check_id="chk_fit_edge_distance",
        metric_keys=["hole_center_to_edge_mm", "hole_diameter_mm"],
    ),
    _rule(
        "fit_printed_mating_clearance",
        "assembly_fit",
        "warn",
        "FDM 打印配合单边间隙：0.1–0.6 mm（常用 0.2–0.4 mm）",
        "打印件活动配合单边间隙 printed_clearance_per_side_mm 不在 [0.1, 0.6] mm 内时触发。",
        "FDM 打印活动配合单边间隙 0.2–0.4 mm（紧配 0.1–0.2 mm；需打磨/铰孔时取小值）；以自家打印机试块校准为准。",
        "打印件因熔丝膨胀、尺寸收缩与层纹，实际尺寸偏差常在 ±0.1–0.3 mm；间隙过小装不进，过大晃动定位不准。",
        _src(_SRC_FDM + "；FDM 配合间隙经验值"),
        check_id="chk_fit_printed_clearance",
        metric_keys=["printed_clearance_per_side_mm"],
    ),
    _rule(
        "fit_sliding_clearance_typical",
        "assembly_fit",
        "info",
        "机加滑动/旋转配合间隙常识（H7/g6、H7/f7 类）",
        "需要相对滑动或旋转的孔轴配合（非打印件）按公差带选取间隙。",
        "一般滑动配合直径间隙约 0.02–0.10 mm（Ø10–50 常用档，对应 H7/g6、H7/f7 类）；高精度主轴/轴承按轴承手册选取，不以经验值代替。",
        "间隙过小会卡滞/发热咬死，过大则晃动、精度差；配合性质应由公差带表与工况计算确定。",
        _src(_SRC_FIT),
    ),
    _rule(
        "fit_press_fit_interference",
        "assembly_fit",
        "info",
        "过盈/压配配合常识（H7/p6 类）",
        "轴承外圈、衬套、销等压入配合需按过盈量设计，并校核压入应力。",
        "Ø10–50 钢件典型过盈量约 0.01–0.05 mm（H7/p6、H7/s6 类）；压入端倒角 15°–30°；铝合金/塑料过盈量减小并需试验验证。",
        "过盈太小会松脱打滑，过大会压伤配合面或胀裂座孔（尤其铝合金与塑料）；必须按公差带表并核算材料许用应力。",
        _src(_SRC_FIT),
    ),
    _rule(
        "fit_washer_face_spotface",
        "assembly_fit",
        "info",
        "螺栓头/螺母支承面：粗面或斜面需锪平/沉孔",
        "铸件、粗加工面或斜面上拧螺栓时，支承面应锪平或做沉孔，保证螺栓头/垫圈全接触。",
        "锪平直径 ≥1.6×螺纹公称直径（常见取 1.6–2×d，约垫圈外径 + 余量）；支承面应垂直于螺栓轴线，否则预紧力偏载易松。",
        "支承面不平会让螺栓受弯、局部压溃并随振动松动；锪平/沉孔是最常见的规范做法。",
        _src(_SRC_FIT),
    ),
    _rule(
        "fit_hole_shaft_tolerance_bands",
        "assembly_fit",
        "info",
        "孔轴配合公差带选型（ISO 286-2 / GB/T 1800.2）",
        "设计间隙、过渡或过盈配合时，直接选用标准公差带组合并在图纸标注。",
        "间隙配合 H7/g6、H7/h6；过渡 H7/k6、H7/m6；过盈 H7/p6、H7/s6；具体极限偏差按 ISO 286-2 / GB/T 1800.2 查表。",
        "标准公差带保证刀具、量具与加工厂通用；口头写「紧配/松配」无法验收且易超差。",
        _src(_SRC_FIT),
    ),
]

_BY_ID: dict[str, dict[str, Any]] = {r["rule_id"]: r for r in RULES}


def _public_rule(rule: Mapping[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(dict(rule))


# --------------------------------------------------------------------------- #
# 查询 / 筛选
# --------------------------------------------------------------------------- #
def normalize_category(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise KnowledgeBaseFilterError("category must be a string")
    key = value.strip().lower()
    if key == "":
        return None
    if key not in CATEGORY_ALIASES:
        raise KnowledgeBaseFilterError(f"unknown category {value!r}; allowed: {list(CATEGORIES)} (aliases: fdm, cnc, sheet, assembly)")
    return CATEGORY_ALIASES[key]


def rule_ids() -> list[str]:
    return [r["rule_id"] for r in RULES]


def list_rules(category: str | None = None, severity: str | None = None, q: str | None = None) -> list[dict[str, Any]]:
    """Return rule metadata copies filtered by category (or alias), severity and keyword."""
    cat = normalize_category(category)
    sev: str | None = None
    if severity is not None and str(severity).strip() != "":
        sev = str(severity).strip().lower()
        if sev not in SEVERITIES:
            raise KnowledgeBaseFilterError(f"unknown severity {severity!r}; allowed: {list(SEVERITIES)}")
    needle = q.strip().lower() if isinstance(q, str) and q.strip() else None
    out: list[dict[str, Any]] = []
    for r in RULES:
        if cat is not None and r["category"] != cat:
            continue
        if sev is not None and r["severity"] != sev:
            continue
        if needle is not None:
            hay = " ".join(
                str(r.get(k, ""))
                for k in ("rule_id", "title", "condition_summary", "recommended_range", "rationale", "source_note", "category")
            ).lower()
            if needle not in hay:
                continue
        out.append(_public_rule(r))
    return out


def get_rule(rule_id: str | None) -> dict[str, Any] | None:
    if not isinstance(rule_id, str):
        return None
    r = _BY_ID.get(rule_id.strip())
    return _public_rule(r) if r is not None else None


def checkable_rules() -> list[dict[str, Any]]:
    return [_public_rule(r) for r in RULES if r["checkable"]]


def knowledge_base_document(
    *,
    category: str | None = None,
    severity: str | None = None,
    q: str | None = None,
) -> dict[str, Any]:
    """JSON-serializable payload for ``GET /api/v2/knowledge-base/rules``."""
    rules = list_rules(category=category, severity=severity, q=q)
    return {
        "schema_version": KB_SCHEMA_VERSION,
        "module": "engineering_knowledge_base",
        "title": "工程规则知识库（FDM / CNC / 钣金 / 装配与配合）",
        "disclaimer": KB_DISCLAIMER,
        "note": "所有阈值为工程经验参考值，不是标准条文；每条规则附 source_note 来源说明，checkable=true 的规则可用 POST /api/v2/knowledge-base/check 机检。",
        "categories": [{"id": k, "label": v} for k, v in CATEGORY_LABELS.items()],
        "severities": list(SEVERITIES),
        "filters": {"category": normalize_category(category), "severity": (severity.strip().lower() if isinstance(severity, str) and severity.strip() else None), "q": (q if isinstance(q, str) and q.strip() else None)},
        "total_rules": len(RULES),
        "checkable_count": sum(1 for r in RULES if r["checkable"]),
        "count": len(rules),
        "rules": rules,
    }


# --------------------------------------------------------------------------- #
# 批量机检
# --------------------------------------------------------------------------- #
def _resolve_rule_selection(
    categories: Iterable[str] | None,
    severities: Iterable[str] | None,
    rule_ids_filter: Iterable[str] | None,
) -> list[dict[str, Any]]:
    selected = list(RULES)
    if categories is not None:
        cats = [normalize_category(c) for c in categories]
        if any(c is None for c in cats):
            raise KnowledgeBaseFilterError("categories 列表中不能有空值")
        cat_set = set(cats)
        selected = [r for r in selected if r["category"] in cat_set]
    if severities is not None:
        sevs: list[str] = []
        for s in severities:
            if not isinstance(s, str) or s.strip().lower() not in SEVERITIES:
                raise KnowledgeBaseFilterError(f"unknown severity {s!r}; allowed: {list(SEVERITIES)}")
            sevs.append(s.strip().lower())
        sev_set = set(sevs)
        selected = [r for r in selected if r["severity"] in sev_set]
    if rule_ids_filter is not None:
        wanted: list[str] = []
        for rid in rule_ids_filter:
            if not isinstance(rid, str) or rid not in _BY_ID:
                raise KnowledgeBaseFilterError(f"unknown rule_id {rid!r}")
            wanted.append(rid)
        wanted_set = set(wanted)
        selected = [r for r in selected if r["rule_id"] in wanted_set]
    return [r for r in selected if r["checkable"]]


def check_metrics(
    metrics: Mapping[str, Any],
    *,
    categories: Iterable[str] | None = None,
    severities: Iterable[str] | None = None,
    rule_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Run every selected checkable rule against ``metrics``.

    * ``metrics`` must be a non-empty mapping of metric name → finite number (or None);
      unknown extra keys are ignored and listed in ``ignored_metric_keys``.
    * Each result carries ``state`` in ``triggered | pass | missing_input |
      invalid_input | not_applicable`` and ``triggered: bool`` (True only for hits).
    * ``hits`` lists only triggered results, sorted by severity (critical → warn → info).
    * Raises :class:`KnowledgeBaseFilterError` for invalid filters or empty metrics.
    """
    if not isinstance(metrics, Mapping):
        raise KnowledgeBaseFilterError("metrics must be an object mapping metric names to numbers")
    if len(metrics) == 0:
        raise KnowledgeBaseFilterError("metrics must contain at least one metric")
    selected = _resolve_rule_selection(categories, severities, rule_ids)
    known_input_keys = {k for r in selected for k in (*r["metric_keys"], *r["optional_metric_keys"])}

    results: list[dict[str, Any]] = []
    for r in selected:
        checker = CHECKERS[r["check_id"]]
        outcome = checker(metrics)
        state = outcome.get("state", "missing_input")
        if state not in ("triggered", "pass", "missing_input", "invalid_input", "not_applicable"):  # pragma: no cover - 编程守护
            state = "invalid_input"
        result = {
            "rule_id": r["rule_id"],
            "category": r["category"],
            "severity": r["severity"],
            "title": r["title"],
            "state": state,
            "triggered": state == "triggered",
            "message": outcome.get("message", ""),
            "observed": outcome.get("observed", {}),
            "threshold": outcome.get("threshold", {}),
            "recommended_range": r["recommended_range"],
            "condition_summary": r["condition_summary"],
            "rationale": r["rationale"],
            "source_note": r["source_note"],
        }
        results.append(result)

    sev_rank = {"critical": 0, "warn": 1, "info": 2}
    hits = sorted([x for x in results if x["triggered"]], key=lambda x: (sev_rank.get(x["severity"], 9), x["rule_id"]))
    counts = {s: sum(1 for x in results if x["state"] == s) for s in ("pass", "triggered", "missing_input", "invalid_input", "not_applicable")}
    hits_by_sev = {s: sum(1 for x in hits if x["severity"] == s) for s in SEVERITIES}
    input_keys = sorted(str(k) for k in metrics.keys())
    return {
        "schema_version": KB_SCHEMA_VERSION,
        "module": "engineering_knowledge_base",
        "disclaimer": KB_DISCLAIMER,
        "input_metric_keys": input_keys,
        "ignored_metric_keys": sorted(k for k in input_keys if k not in known_input_keys),
        "filters": {
            "categories": (list(categories) if categories is not None else None),
            "severities": (list(severities) if severities is not None else None),
            "rule_ids": (list(rule_ids) if rule_ids is not None else None),
        },
        "considered_count": len(results),
        "results": results,
        "hits": hits,
        "summary": {
            "considered": len(results),
            "pass": counts["pass"],
            "triggered": counts["triggered"],
            "missing_input": counts["missing_input"],
            "invalid_input": counts["invalid_input"],
            "not_applicable": counts["not_applicable"],
            "hits_by_severity": hits_by_sev,
            "hit_rule_ids": [h["rule_id"] for h in hits],
        },
    }


__all__ = [
    "CATEGORIES",
    "CATEGORY_ALIASES",
    "CATEGORY_LABELS",
    "CHECKERS",
    "CNC_REFERENCE_ENVELOPE_MM",
    "FDM_DESKTOP_ENVELOPE_MM",
    "ISO273_MEDIUM_CLEARANCE_HOLE_MM",
    "KB_DISCLAIMER",
    "KB_SCHEMA_VERSION",
    "KnowledgeBaseFilterError",
    "RULES",
    "SEVERITIES",
    "STANDARD_DRILL_DIAMETERS_MM",
    "check_metrics",
    "checkable_rules",
    "get_rule",
    "knowledge_base_document",
    "list_rules",
    "normalize_category",
    "rule_ids",
]
