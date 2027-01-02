"""C5: 多引擎共享的参数化几何白名单（box / cylinder / mounting_plate）。

两个次引擎适配器（CadQuery / OpenSCAD）共用同一套**严格参数白名单与数值校验**：
  * 形状名白名单：``box`` / ``cylinder`` / ``mounting_plate``；
  * 参数名白名单 + 硬边界 [lo, hi] + 默认值；
  * 只接受真正的数值（拒绝 bool / 字符串 / NaN / inf）——**从根上杜绝脚本注入**
    （任何 ``"10; cube(99)"`` / ``"10; include <evil.scad>"`` 都会被结构化拒收）；
  * 跨参数约束（安装板孔径 / 边距）；
  * 解析期望几何（包围盒尺寸 + 体积），供真实执行后回读对比。

所有长度单位 mm；三个形状均以原点为中心（包围盒尺寸与是否居中无关）。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

SHAPES: tuple[str, ...] = ("box", "cylinder", "mounting_plate")


@dataclass(frozen=True)
class ParamRule:
    lo: float
    hi: float
    default: float
    unit: str = "mm"


SHAPE_RULES: dict[str, dict[str, ParamRule]] = {
    "box": {
        "length": ParamRule(0.5, 2000.0, 100.0),
        "width": ParamRule(0.5, 2000.0, 60.0),
        "height": ParamRule(0.5, 2000.0, 20.0),
    },
    "cylinder": {
        "radius": ParamRule(0.25, 1000.0, 15.0),
        "height": ParamRule(0.5, 2000.0, 40.0),
    },
    "mounting_plate": {
        "plate_length": ParamRule(10.0, 2000.0, 100.0),
        "plate_width": ParamRule(10.0, 2000.0, 60.0),
        "thickness": ParamRule(1.0, 200.0, 8.0),
        "hole_diameter": ParamRule(0.5, 500.0, 6.0),
        "margin": ParamRule(1.0, 500.0, 12.0),
    },
}

SHAPE_DESCRIPTIONS: dict[str, str] = {
    "box": "中心在原点、边长 length × width × height 的长方体",
    "cylinder": "轴线沿 Z、中心在原点、半径 radius、高 height 的圆柱",
    "mounting_plate": "plate_length × plate_width × thickness 的矩形安装板，四角各 1 个通孔（孔径 hole_diameter，孔心距板边 margin）",
}

BBOX_TOL_CADQUERY_MM = 0.05
VOLUME_REL_TOL_CADQUERY = 1.0e-3
BBOX_TOL_OPENSCAD_MM = 0.05
VOLUME_REL_TOL_OPENSCAD = 5.0e-3


class EngineParamError(ValueError):
    """引擎参数 / 脚本校验的结构化错误。"""

    def __init__(self, code: str, message: str, *, issues: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.issues: list[dict[str, Any]] = list(issues or [])

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.issues:
            out["issues"] = [dict(i) for i in self.issues]
        return out

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"EngineParamError(code={self.code!r}, message={self.message!r})"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate_shape_params(shape: Any, params: Any = None) -> dict[str, float]:
    """严格校验形状名与参数；返回规范化后的 ``{参数名: float}``。

    缺省参数取默认值；未知参数、类型错误（含 bool/str/None）、非有限数、越界、
    跨参数冲突全部抛 :class:`EngineParamError`（``issues`` 逐项定位）。
    """
    if not isinstance(shape, str) or shape not in SHAPE_RULES:
        raise EngineParamError(
            "INVALID_SHAPE",
            f"unknown shape {shape!r}; allowed: {list(SHAPES)}",
            issues=[{"field": "shape", "code": "unknown_shape", "message": f"allowed: {list(SHAPES)}"}],
        )
    if params is None:
        params = {}
    if not isinstance(params, Mapping):
        raise EngineParamError(
            "INVALID_PARAMS",
            "params must be a JSON object of numeric values",
            issues=[{"field": "params", "code": "invalid_type", "message": "params must be an object"}],
        )

    rules = SHAPE_RULES[shape]
    issues: list[dict[str, Any]] = []
    for key in params.keys():
        if not isinstance(key, str) or key not in rules:
            issues.append(
                {
                    "field": str(key)[:64],
                    "code": "unknown_parameter",
                    "message": f"unknown parameter for shape {shape!r}; allowed: {sorted(rules)}",
                }
            )

    out: dict[str, float] = {}
    for name, rule in rules.items():
        raw = params[name] if name in params else rule.default
        if not _is_number(raw):
            issues.append(
                {
                    "field": name,
                    "code": "invalid_type",
                    "message": f"{name} must be a number (mm), got {type(raw).__name__}",
                }
            )
            continue
        val = float(raw)
        if not math.isfinite(val):
            issues.append({"field": name, "code": "non_finite", "message": f"{name} must be finite"})
            continue
        if val < rule.lo or val > rule.hi:
            issues.append(
                {
                    "field": name,
                    "code": "out_of_range",
                    "message": f"{name} must be within [{rule.lo}, {rule.hi}] mm, got {val}",
                }
            )
            continue
        out[name] = val

    if issues:
        raise EngineParamError("INVALID_PARAMS", "shape parameters failed validation", issues=issues)

    if shape == "mounting_plate":
        length = out["plate_length"]
        width = out["plate_width"]
        hole_d = out["hole_diameter"]
        margin = out["margin"]
        short = min(length, width)
        if hole_d >= 0.5 * short - 0.5:
            issues.append(
                {
                    "field": "hole_diameter",
                    "code": "hole_too_large",
                    "message": f"hole_diameter must be < half of min(plate_length, plate_width) - 0.5 mm (got {hole_d})",
                }
            )
        if margin < hole_d / 2.0 + 0.5:
            issues.append(
                {
                    "field": "margin",
                    "code": "margin_too_small",
                    "message": f"margin must be >= hole_diameter/2 + 0.5 mm (got {margin})",
                }
            )
        if margin > 0.5 * short - hole_d / 2.0 - 0.5:
            issues.append(
                {
                    "field": "margin",
                    "code": "margin_too_large",
                    "message": f"margin must be <= min(plate_length, plate_width)/2 - hole_diameter/2 - 0.5 mm (got {margin})",
                }
            )
        if issues:
            raise EngineParamError("INVALID_PARAMS", "mounting_plate constraints failed", issues=issues)

    return out


def expected_metrics(shape: str, params: Mapping[str, float]) -> dict[str, Any]:
    """解析期望几何（包围盒尺寸 mm + 体积 mm³）。"""
    p = dict(params)
    if shape == "box":
        bbox = [p["length"], p["width"], p["height"]]
        volume = p["length"] * p["width"] * p["height"]
    elif shape == "cylinder":
        r = p["radius"]
        bbox = [2.0 * r, 2.0 * r, p["height"]]
        volume = math.pi * r * r * p["height"]
    elif shape == "mounting_plate":
        length, width, t = p["plate_length"], p["plate_width"], p["thickness"]
        r = p["hole_diameter"] / 2.0
        bbox = [length, width, t]
        volume = length * width * t - 4.0 * math.pi * r * r * t
    else:  # pragma: no cover - guarded by validate_shape_params
        raise EngineParamError("INVALID_SHAPE", f"unknown shape {shape!r}")
    return {
        "shape": shape,
        "bbox_size_mm": [round(float(v), 6) for v in bbox],
        "volume_mm3": float(volume),
        "formula": _FORMULA[shape],
    }


_FORMULA: dict[str, str] = {
    "box": "length * width * height",
    "cylinder": "pi * radius^2 * height",
    "mounting_plate": "plate_length * plate_width * thickness - 4 * pi * (hole_diameter / 2)^2 * thickness",
}


def compare_geometry(
    expected: Mapping[str, Any],
    measured_bbox: list[float] | tuple[float, ...],
    measured_volume: float,
    *,
    bbox_tol_mm: float,
    volume_rel_tol: float,
) -> dict[str, Any]:
    """对比实测包围盒/体积与解析期望。"""
    exp_bbox = [float(v) for v in expected["bbox_size_mm"]]
    exp_vol = float(expected["volume_mm3"])
    bbox_err = max(abs(float(measured_bbox[i]) - exp_bbox[i]) for i in range(3))
    vol_abs = abs(float(measured_volume) - exp_vol)
    vol_rel = vol_abs / max(abs(exp_vol), 1e-12)
    within = bool(bbox_err <= bbox_tol_mm and vol_rel <= volume_rel_tol)
    return {
        "bbox_size_mm": [round(float(v), 6) for v in measured_bbox],
        "expected_bbox_size_mm": exp_bbox,
        "bbox_max_abs_error_mm": round(bbox_err, 9),
        "volume_mm3": round(float(measured_volume), 6),
        "expected_volume_mm3": round(exp_vol, 6),
        "volume_abs_error_mm3": round(vol_abs, 6),
        "volume_rel_error": round(vol_rel, 9),
        "bbox_tol_mm": bbox_tol_mm,
        "volume_rel_tol": volume_rel_tol,
        "within_tolerance": within,
    }


__all__ = [
    "BBOX_TOL_CADQUERY_MM",
    "BBOX_TOL_OPENSCAD_MM",
    "EngineParamError",
    "ParamRule",
    "SHAPES",
    "SHAPE_DESCRIPTIONS",
    "SHAPE_RULES",
    "VOLUME_REL_TOL_CADQUERY",
    "VOLUME_REL_TOL_OPENSCAD",
    "compare_geometry",
    "expected_metrics",
    "validate_shape_params",
]
