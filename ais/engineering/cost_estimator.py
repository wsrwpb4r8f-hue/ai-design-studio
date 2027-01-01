"""选项 B 第五棒：透明参数化成本参考估算（FDM 3D 打印 / CNC 铣削）。

⚠️ 这不是实时商业报价，也不联网抓价：所有单价/费率/速率都是**公开经验参考区间的
显式参数**（离线整理，未联网逐条复核），按公开公式做参数化估算，输出 min / mid /
max 三档区间与完整 breakdown 明细，方便人工逐项核对与替换为真实报价参数。

强制字段（每次结果必带）：
  * ``is_estimate = True``
  * ``basis = "parametric_reference_model"``
  * ``currency = "CNY"``（只支持 CNY；其他币种结构化报错 ``UNSUPPORTED_CURRENCY``）
  * ``disclaimer = "公开经验参考估算，非实时商业报价，实际价格以加工厂核价为准"``

FDM 3D 打印模型（简化壳层 + 等效挤出速率）::

    有效打印体积 mm³ = 壳层体积 + infill_fraction × 芯部体积
        （壳层体积 = min(实体体积, 表面积 × 壳厚)；
          缺表面积时退化为 100% 实心体积并在 assumptions 中写明）
    打印质量 g       = 有效打印体积 cm³ × 密度(材料库区间 low/typical/high)
    打印时长 h       = 有效打印体积 mm³ ÷ 等效挤出速率 mm³/h
    单件可变成本     = 质量 × 线材单价(元/g) + 时长 × 机时费率(元/h)
    单件成本         = 单件可变成本 + 起步准备费 ÷ 数量
    总价            = 单件成本 × 数量 = 单件可变成本 × 数量 + 起步准备费

CNC 铣削模型（毛坯包络 + 去料体积）::

    毛坯包络 mm     = 零件包络 + 2 × 每边余量（默认 5 mm/边）
    毛坯体积 mm³    = 毛坯三边乘积
    去料体积 mm³    = 毛坯体积 − 零件净体积
    切削时长 h      = 去料体积 ÷ (等效平均去料速率 mm³/min × 60)
    材料成本        = 毛坯体积 mm³ × 密度 kg/mm³ × 材料单价(元/kg)
    单件成本        = 材料成本 + 切削时长 × 机时费率 + (编程费 + 装夹次数 × 装夹费) ÷ 数量
    总价            = 单件成本 × 数量

min / mid / max 口径：min = 低材料单价 + 高加工速率/高挤出速率 + 低机时费率 + 低
起步费；mid = 典型值；max = 高材料单价 + 低加工速率/低挤出速率 + 高机时费率 + 高
起步费。三者按构造必然满足 ``min <= mid <= max``（代码内仍显式校验）。
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from ais.engineering.errors import EngineeringInputError
from ais.engineering.materials import PROCESS_LABELS, get_material

# --------------------------------------------------------------------------- #
# 强制口径常量
# --------------------------------------------------------------------------- #
COST_BASIS = "parametric_reference_model"
COST_CURRENCY = "CNY"
COST_DISCLAIMER = "公开经验参考估算，非实时商业报价，实际价格以加工厂核价为准"
COST_SOURCE_NOTE = (
    "单价/费率/速率均为公开经验参考区间（离线整理，未联网逐条复核具体供应商与日期）；"
    "地区、数量、精度、表面处理与加工厂产能都会显著改变实际价格。"
)
SUPPORTED_COST_PROCESSES: tuple[str, ...] = ("fdm_3d_print", "cnc_milling")

DEFAULT_INFILL_FRACTION = 0.20
DEFAULT_SHELL_THICKNESS_MM = 1.2
DEFAULT_STOCK_MARGIN_MM = 5.0

# --------------------------------------------------------------------------- #
# 公开经验参考参数（CNY；low/typical/high 三档）
# --------------------------------------------------------------------------- #
FDM_FILAMENT_PRICE_CNY_PER_G: dict[str, dict[str, float]] = {
    "pla": {"low": 0.08, "typical": 0.11, "high": 0.16},
    "petg": {"low": 0.10, "typical": 0.14, "high": 0.20},
    "abs": {"low": 0.09, "typical": 0.13, "high": 0.18},
    "nylon_pa12": {"low": 0.45, "typical": 0.75, "high": 1.20},
}
FDM_MACHINE_RATE_CNY_PER_H: dict[str, float] = {"low": 5.0, "typical": 10.0, "high": 15.0}
FDM_SETUP_FEE_CNY: dict[str, float] = {"low": 5.0, "typical": 10.0, "high": 20.0}
FDM_EXTRUSION_RATE_MM3_PER_H: dict[str, float] = {
    # 参考口径：0.4 mm 喷嘴 × 0.2 mm 层高 × 约 37.5–75 mm/s 等效体积流量
    "low": 10800.0,   # 3.0 mm³/s
    "typical": 14400.0,  # 4.0 mm³/s
    "high": 21600.0,  # 6.0 mm³/s
}

CNC_STOCK_PRICE_CNY_PER_KG: dict[str, dict[str, float]] = {
    "aluminum_6061_t6": {"low": 25.0, "typical": 35.0, "high": 45.0},
    "steel_304": {"low": 20.0, "typical": 30.0, "high": 40.0},
    "steel_q235": {"low": 5.0, "typical": 7.5, "high": 10.0},
    "brass_c360": {"low": 45.0, "typical": 60.0, "high": 75.0},
    "titanium_gr5": {"low": 180.0, "typical": 260.0, "high": 350.0},
}
CNC_MRR_MM3_PER_MIN: dict[str, dict[str, float]] = {
    # 小型三轴 CNC 粗+精综合的等效平均去料速率参考值（非理论峰值）
    "aluminum_6061_t6": {"low": 1200.0, "typical": 2000.0, "high": 3200.0},
    "steel_304": {"low": 200.0, "typical": 400.0, "high": 650.0},
    "steel_q235": {"low": 350.0, "typical": 600.0, "high": 900.0},
    "brass_c360": {"low": 2000.0, "typical": 3500.0, "high": 5000.0},
    "titanium_gr5": {"low": 80.0, "typical": 150.0, "high": 250.0},
}
CNC_MACHINE_RATE_CNY_PER_H: dict[str, float] = {"low": 60.0, "typical": 100.0, "high": 150.0}
CNC_SETUP_FEE_CNY: dict[str, float] = {"low": 30.0, "typical": 50.0, "high": 100.0}
CNC_PROGRAMMING_FEE_CNY: dict[str, float] = {"low": 100.0, "typical": 200.0, "high": 400.0}


# --------------------------------------------------------------------------- #
# 校验小工具
# --------------------------------------------------------------------------- #
def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _positive(v: Any, code: str, field: str) -> float:
    if not _is_num(v):
        raise EngineeringInputError(code, f"{field} must be a finite number > 0, got {v!r}", field=field)
    f = float(v)
    if f <= 0.0:
        raise EngineeringInputError(code, f"{field} must be > 0, got {v!r}", field=field)
    return f


def _validate_quantity(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise EngineeringInputError("INVALID_QUANTITY", f"quantity must be an integer >= 1, got {v!r}", field="quantity")
    return int(v)


def _validate_setup_count(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise EngineeringInputError("INVALID_SETUP_COUNT", f"setup_count must be an integer >= 1, got {v!r}", field="setup_count")
    return int(v)


def _validate_currency(currency: Any) -> str:
    if not isinstance(currency, str) or currency.strip().upper() != COST_CURRENCY:
        raise EngineeringInputError(
            "UNSUPPORTED_CURRENCY",
            f"only currency {COST_CURRENCY!r} is supported by the reference rate tables, got {currency!r}",
            field="currency",
        )
    return COST_CURRENCY


def _r4(x: float) -> float:
    v = round(float(x), 4)
    return 0.0 if v == 0 else v


def _tier_dict(lo: float, mid: float, hi: float) -> dict[str, float]:
    lo_f, mid_f, hi_f = float(lo), float(mid), float(hi)
    if not (lo_f <= mid_f <= hi_f + 1e-9):  # pragma: no cover - construction guard
        raise EngineeringInputError(
            "INTERNAL_NON_MONOTONIC",
            f"internal cost tiers not monotonic: min={lo_f} mid={mid_f} max={hi_f}",
        )
    return {"min": _r4(lo_f), "mid": _r4(mid_f), "max": _r4(hi_f)}


# --------------------------------------------------------------------------- #
# FDM 3D 打印
# --------------------------------------------------------------------------- #
def estimate_fdm_cost(
    *,
    material_id: str,
    volume_mm3: float,
    surface_area_mm2: float | None = None,
    infill_fraction: float = DEFAULT_INFILL_FRACTION,
    shell_thickness_mm: float = DEFAULT_SHELL_THICKNESS_MM,
    quantity: int = 1,
    currency: str = COST_CURRENCY,
) -> dict[str, Any]:
    """Parametric reference cost estimate for FDM 3D printing (CNY, not a quote)."""
    cur = _validate_currency(currency)
    qty = _validate_quantity(quantity)
    material = get_material(material_id)
    if material is None:
        raise EngineeringInputError(
            "UNKNOWN_MATERIAL",
            f"unknown material_id {material_id!r}; GET /api/v2/engineering/materials lists valid ids",
            field="material_id",
        )
    mid_id = material["id"]
    if mid_id not in FDM_FILAMENT_PRICE_CNY_PER_G:
        raise EngineeringInputError(
            "MATERIAL_NOT_SUPPORTED_FOR_PROCESS",
            f"material {mid_id!r} has no FDM filament reference price (supported: {sorted(FDM_FILAMENT_PRICE_CNY_PER_G)})",
            field="material_id",
            process="fdm_3d_print",
        )
    vol = _positive(volume_mm3, "INVALID_VOLUME", "volume_mm3")
    if not _is_num(infill_fraction) or not (0.0 <= float(infill_fraction) <= 1.0):
        raise EngineeringInputError(
            "INVALID_INFILL_FRACTION",
            f"infill_fraction must be a number in [0, 1], got {infill_fraction!r}",
            field="infill_fraction",
        )
    infill = float(infill_fraction)
    shell_t = _positive(shell_thickness_mm, "INVALID_SHELL_THICKNESS", "shell_thickness_mm")
    area: float | None = None
    if surface_area_mm2 is not None:
        area = _positive(surface_area_mm2, "INVALID_SURFACE_AREA", "surface_area_mm2")

    if area is not None:
        shell_vol = min(vol, area * shell_t)
        core_vol = max(0.0, vol - shell_vol)
        eff_vol = shell_vol + infill * core_vol
        eff_basis = "simplified_shell_model: min(volume, surface_area × shell_thickness) + infill_fraction × core"
    else:
        shell_vol = vol
        core_vol = 0.0
        eff_vol = vol
        eff_basis = "solid_100pct_fallback_no_surface_area"

    eff_cm3 = eff_vol / 1000.0
    rho = float(material["density_g_cm3"])
    rho_lo, rho_hi = (float(x) for x in material["density_range_g_cm3"])
    price = FDM_FILAMENT_PRICE_CNY_PER_G[mid_id]
    mach = FDM_MACHINE_RATE_CNY_PER_H
    setup = FDM_SETUP_FEE_CNY
    rates = FDM_EXTRUSION_RATE_MM3_PER_H

    mass_lo, mass_mid, mass_hi = eff_cm3 * rho_lo, eff_cm3 * rho, eff_cm3 * rho_hi

    # tier pairing: min → lowest price/density × fastest rate × lowest machine rate × lowest setup
    mat_min = mass_lo * price["low"]
    mat_mid = mass_mid * price["typical"]
    mat_max = mass_hi * price["high"]

    h_min = eff_vol / rates["high"]
    h_mid = eff_vol / rates["typical"]
    h_max = eff_vol / rates["low"]

    mach_min = h_min * mach["low"]
    mach_mid = h_mid * mach["typical"]
    mach_max = h_max * mach["high"]

    setup_min = setup["low"] / qty
    setup_mid = setup["typical"] / qty
    setup_max = setup["high"] / qty

    variable_min, variable_mid, variable_max = mat_min + mach_min, mat_mid + mach_mid, mat_max + mach_max
    unit_min, unit_mid, unit_max = variable_min + setup_min, variable_mid + setup_mid, variable_max + setup_max

    unit_cost = _tier_dict(unit_min, unit_mid, unit_max)
    total_cost = _tier_dict(unit_min * qty, unit_mid * qty, unit_max * qty)

    formula = (
        "effective_volume = min(V, A × shell_t) + infill × (V - min(V, A × shell_t)); "
        "unit_cost = mass_g × filament_CNY_per_g + (effective_volume / extrusion_mm3_per_h) × machine_CNY_per_h "
        "+ setup_fee_CNY / quantity"
    )
    return {
        "schema_version": "1.0",
        "module": "cost_estimator",
        "title": "FDM 3D 打印参数化成本参考估算",
        "is_estimate": True,
        "basis": COST_BASIS,
        "currency": cur,
        "disclaimer": COST_DISCLAIMER,
        "is_price_quote": False,
        "process": "fdm_3d_print",
        "process_label": PROCESS_LABELS["fdm_3d_print"],
        "material_id": mid_id,
        "quantity": qty,
        "inputs": {
            "volume_mm3": _r4(vol),
            "surface_area_mm2": _r4(area) if area is not None else None,
            "infill_fraction": infill,
            "shell_thickness_mm": shell_t,
            "effective_volume_mm3": _r4(eff_vol),
            "effective_volume_basis": eff_basis,
            "shell_volume_mm3": _r4(shell_vol),
            "core_volume_mm3": _r4(core_vol),
            "density_g_cm3": rho,
            "density_range_g_cm3": [rho_lo, rho_hi],
            "quantity": qty,
        },
        "unit_cost": unit_cost,
        "total_cost": total_cost,
        "breakdown": {
            "per_unit": {
                "material": _tier_dict(mat_min, mat_mid, mat_max),
                "machine_time": _tier_dict(mach_min, mach_mid, mach_max),
                "setup_amortized": _tier_dict(setup_min, setup_mid, setup_max),
                "unit_total": unit_cost,
            },
            "one_time": {"setup_fee": _tier_dict(setup["low"], setup["typical"], setup["high"])},
            "intermediate": {
                "print_mass_g": {"min": _r4(mass_lo), "mid": _r4(mass_mid), "max": _r4(mass_hi)},
                "print_time_h": {"min": _r4(h_min), "mid": _r4(h_mid), "max": _r4(h_max)},
            },
            "rates_reference": {
                "filament_price_CNY_per_g": dict(price),
                "machine_rate_CNY_per_h": dict(mach),
                "setup_fee_CNY": dict(setup),
                "extrusion_rate_mm3_per_h": dict(rates),
            },
            "formula": formula,
        },
        "assumptions": [
            "公开经验参考单价/费率区间（离线整理，未联网逐条复核），非供应商实时报价",
            (
                f"FDM 简化壳层模型：壳厚 {shell_t:g} mm、填充 {infill:.0%}（壳层体积 = min(体积, 表面积×壳厚)）"
                if area is not None
                else "未提供表面积：无法做壳层模型，按 100% 实心体积估算（保守上限）"
            ),
            "等效挤出速率按 0.4 mm 喷嘴、0.2 mm 层高、约 3–6 mm³/s 体积流量折算，未计回抽/换层/首层减速",
            "密度取材料库典型值及区间；打印件实际表观密度受壁数/顶底层/填充图案影响",
            "未计支撑耗材、失败重打、后处理（打磨/上色/退火）与运费税费",
            f"起步准备费按每次打印任务计一次，批量 q={qty} 时按数量摊薄（起步费 ÷ q）",
        ],
        "uncertainty": (
            "区间来自公开参考单价/费率/速率上下界组合，实际价格受地区、机型、批量、精度与交期影响，"
            "可能落在区间之外；仅作预算初估与方案对比，不作报价依据"
        ),
        "source_note": COST_SOURCE_NOTE,
    }


# --------------------------------------------------------------------------- #
# CNC 铣削
# --------------------------------------------------------------------------- #
def estimate_cnc_cost(
    *,
    material_id: str,
    volume_mm3: float,
    bbox_size_mm: Sequence[float],
    quantity: int = 1,
    setup_count: int = 1,
    stock_margin_mm: float = DEFAULT_STOCK_MARGIN_MM,
    currency: str = COST_CURRENCY,
) -> dict[str, Any]:
    """Parametric reference cost estimate for CNC milling (CNY, not a quote)."""
    cur = _validate_currency(currency)
    qty = _validate_quantity(quantity)
    setups = _validate_setup_count(setup_count)
    material = get_material(material_id)
    if material is None:
        raise EngineeringInputError(
            "UNKNOWN_MATERIAL",
            f"unknown material_id {material_id!r}; GET /api/v2/engineering/materials lists valid ids",
            field="material_id",
        )
    mid_id = material["id"]
    if mid_id not in CNC_STOCK_PRICE_CNY_PER_KG:
        raise EngineeringInputError(
            "MATERIAL_NOT_SUPPORTED_FOR_PROCESS",
            f"material {mid_id!r} has no CNC stock reference price (supported: {sorted(CNC_STOCK_PRICE_CNY_PER_KG)})",
            field="material_id",
            process="cnc_milling",
        )
    vol = _positive(volume_mm3, "INVALID_VOLUME", "volume_mm3")
    if not isinstance(bbox_size_mm, (list, tuple)) or len(bbox_size_mm) != 3 or not all(_is_num(x) and float(x) > 0 for x in bbox_size_mm):
        raise EngineeringInputError(
            "INVALID_BBOX",
            f"bbox_size_mm must be 3 positive finite numbers, got {bbox_size_mm!r}",
            field="bbox_size_mm",
        )
    bbox = [float(x) for x in bbox_size_mm]
    margin = _positive(stock_margin_mm, "INVALID_STOCK_MARGIN", "stock_margin_mm")

    stock_bbox = [b + 2.0 * margin for b in bbox]
    stock_vol = stock_bbox[0] * stock_bbox[1] * stock_bbox[2]
    if vol > stock_vol + 1e-6:
        raise EngineeringInputError(
            "INVALID_BBOX",
            f"part volume {vol:.4f} mm³ exceeds stock envelope volume {stock_vol:.4f} mm³ "
            f"(bbox {bbox} + {margin:g} mm per side); bbox is inconsistent with volume",
            field="bbox_size_mm",
        )
    removed_vol = max(0.0, stock_vol - vol)

    rho = float(material["density_g_cm3"])
    rho_lo, rho_hi = (float(x) for x in material["density_range_g_cm3"])
    price = CNC_STOCK_PRICE_CNY_PER_KG[mid_id]
    mrr = CNC_MRR_MM3_PER_MIN[mid_id]
    mach = CNC_MACHINE_RATE_CNY_PER_H
    setup = CNC_SETUP_FEE_CNY
    prog = CNC_PROGRAMMING_FEE_CNY

    # mass_kg = volume_mm3 × density_g_cm3 × 1e-6
    mass_lo = stock_vol * rho_lo * 1e-6
    mass_mid = stock_vol * rho * 1e-6
    mass_hi = stock_vol * rho_hi * 1e-6

    mat_min = mass_lo * price["low"]
    mat_mid = mass_mid * price["typical"]
    mat_max = mass_hi * price["high"]

    minutes_min = removed_vol / mrr["high"]
    minutes_mid = removed_vol / mrr["typical"]
    minutes_max = removed_vol / mrr["low"]
    h_min, h_mid, h_max = minutes_min / 60.0, minutes_mid / 60.0, minutes_max / 60.0

    mach_min = h_min * mach["low"]
    mach_mid = h_mid * mach["typical"]
    mach_max = h_max * mach["high"]

    prog_min, prog_mid, prog_max = prog["low"] / qty, prog["typical"] / qty, prog["high"] / qty
    setup_min = setups * setup["low"] / qty
    setup_mid = setups * setup["typical"] / qty
    setup_max = setups * setup["high"] / qty

    one_time_min = prog["low"] + setups * setup["low"]
    one_time_mid = prog["typical"] + setups * setup["typical"]
    one_time_max = prog["high"] + setups * setup["high"]

    variable_min, variable_mid, variable_max = mat_min + mach_min, mat_mid + mach_mid, mat_max + mach_max
    unit_min, unit_mid, unit_max = variable_min + prog_min + setup_min, variable_mid + prog_mid + setup_mid, variable_max + prog_max + setup_max

    unit_cost = _tier_dict(unit_min, unit_mid, unit_max)
    total_cost = _tier_dict(unit_min * qty, unit_mid * qty, unit_max * qty)

    formula = (
        "stock_bbox = bbox + 2 × margin_per_side; removed_volume = stock_volume - part_volume; "
        "unit_cost = stock_mass_kg × stock_CNY_per_kg + (removed_volume / MRR_mm3_per_min / 60) × machine_CNY_per_h "
        "+ (programming_fee_CNY + setup_count × setup_fee_CNY) / quantity"
    )
    return {
        "schema_version": "1.0",
        "module": "cost_estimator",
        "title": "CNC 铣削参数化成本参考估算",
        "is_estimate": True,
        "basis": COST_BASIS,
        "currency": cur,
        "disclaimer": COST_DISCLAIMER,
        "is_price_quote": False,
        "process": "cnc_milling",
        "process_label": PROCESS_LABELS["cnc_milling"],
        "material_id": mid_id,
        "quantity": qty,
        "inputs": {
            "volume_mm3": _r4(vol),
            "bbox_size_mm": [_r4(b) for b in bbox],
            "stock_margin_per_side_mm": margin,
            "stock_bbox_mm": [_r4(b) for b in stock_bbox],
            "stock_volume_mm3": _r4(stock_vol),
            "removed_volume_mm3": _r4(removed_vol),
            "setup_count": setups,
            "quantity": qty,
            "density_g_cm3": rho,
            "density_range_g_cm3": [rho_lo, rho_hi],
        },
        "unit_cost": unit_cost,
        "total_cost": total_cost,
        "breakdown": {
            "per_unit": {
                "material": _tier_dict(mat_min, mat_mid, mat_max),
                "machine_time": _tier_dict(mach_min, mach_mid, mach_max),
                "programming_amortized": _tier_dict(prog_min, prog_mid, prog_max),
                "setup_amortized": _tier_dict(setup_min, setup_mid, setup_max),
                "unit_total": unit_cost,
            },
            "one_time": {
                "programming_fee": _tier_dict(prog["low"], prog["typical"], prog["high"]),
                "setup_fee_total": _tier_dict(setups * setup["low"], setups * setup["typical"], setups * setup["high"]),
                "one_time_total": _tier_dict(one_time_min, one_time_mid, one_time_max),
            },
            "intermediate": {
                "stock_mass_kg": {"min": _r4(mass_lo), "mid": _r4(mass_mid), "max": _r4(mass_hi)},
                "machining_time_h": {"min": _r4(h_min), "mid": _r4(h_mid), "max": _r4(h_max)},
            },
            "rates_reference": {
                "stock_price_CNY_per_kg": dict(price),
                "mrr_mm3_per_min": dict(mrr),
                "machine_rate_CNY_per_h": dict(mach),
                "setup_fee_CNY": dict(setup),
                "programming_fee_CNY": dict(prog),
            },
            "formula": formula,
        },
        "assumptions": [
            "公开经验参考单价/费率/速率区间（离线整理，未联网逐条复核），非加工厂实时报价",
            f"毛坯按轴对齐包络每边 +{margin:g} mm 余量（毛坯体积 = 三边乘积）；未计棒料/板材下料利用率损耗",
            "去料体积 = 毛坯体积 − 零件净体积；等效平均去料速率已综合粗加工与精加工，按材料分档",
            f"装夹次数按 {setups} 次计，每次装夹装夹费与编程费为一次性费用，批量 q={qty} 时摊薄到每件",
            "未计表面处理（阳极氧化/喷砂/电镀）、热处理、精密公差、夹具定制、检测与运费税费",
        ],
        "uncertainty": (
            "区间来自公开参考单价/费率/速率上下界组合；实际价格对批量、公差、表面处理与地区非常敏感，"
            "可能明显偏离区间；仅作预算初估与方案对比，不作报价依据"
        ),
        "source_note": COST_SOURCE_NOTE,
    }


# --------------------------------------------------------------------------- #
# 统一入口
# --------------------------------------------------------------------------- #
def estimate_cost(
    *,
    process: str,
    material_id: str,
    volume_mm3: float,
    bbox_size_mm: Sequence[float] | None = None,
    surface_area_mm2: float | None = None,
    infill_fraction: float | None = None,
    shell_thickness_mm: float | None = None,
    quantity: int = 1,
    setup_count: int = 1,
    stock_margin_mm: float = DEFAULT_STOCK_MARGIN_MM,
    currency: str = COST_CURRENCY,
) -> dict[str, Any]:
    """Dispatch to the FDM or CNC reference estimator by process id."""
    if process not in SUPPORTED_COST_PROCESSES:
        raise EngineeringInputError(
            "INVALID_PROCESS",
            f"invalid process {process!r}; allowed: {list(SUPPORTED_COST_PROCESSES)}",
            field="process",
        )
    if process == "fdm_3d_print":
        return estimate_fdm_cost(
            material_id=material_id,
            volume_mm3=volume_mm3,
            surface_area_mm2=surface_area_mm2,
            infill_fraction=DEFAULT_INFILL_FRACTION if infill_fraction is None else infill_fraction,
            shell_thickness_mm=DEFAULT_SHELL_THICKNESS_MM if shell_thickness_mm is None else shell_thickness_mm,
            quantity=quantity,
            currency=currency,
        )
    return estimate_cnc_cost(
        material_id=material_id,
        volume_mm3=volume_mm3,
        bbox_size_mm=bbox_size_mm if bbox_size_mm is not None else [],  # validated inside
        quantity=quantity,
        setup_count=setup_count,
        stock_margin_mm=stock_margin_mm,
        currency=currency,
    )


__all__ = [
    "CNC_MACHINE_RATE_CNY_PER_H",
    "CNC_MRR_MM3_PER_MIN",
    "CNC_PROGRAMMING_FEE_CNY",
    "CNC_SETUP_FEE_CNY",
    "CNC_STOCK_PRICE_CNY_PER_KG",
    "COST_BASIS",
    "COST_CURRENCY",
    "COST_DISCLAIMER",
    "COST_SOURCE_NOTE",
    "DEFAULT_INFILL_FRACTION",
    "DEFAULT_SHELL_THICKNESS_MM",
    "DEFAULT_STOCK_MARGIN_MM",
    "FDM_EXTRUSION_RATE_MM3_PER_H",
    "FDM_FILAMENT_PRICE_CNY_PER_G",
    "FDM_MACHINE_RATE_CNY_PER_H",
    "FDM_SETUP_FEE_CNY",
    "SUPPORTED_COST_PROCESSES",
    "estimate_cnc_cost",
    "estimate_cost",
    "estimate_fdm_cost",
]
