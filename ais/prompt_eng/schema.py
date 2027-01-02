"""D2 提示词工程：需求状态字段表、枚举、校验与规范化工具。

设计口径
--------
* **确定性规则引擎**：所有字段是普通 JSON 值（str / int / float / bool），便于
  不可变快照哈希、diff 与 API 序列化。
* **只认白名单字段**：未知字段、非法枚举、NaN/Inf、bool 冒充数字一律结构化
  ``INVALID_STATE``，不静默丢弃。
* **不替用户改参数**：校验只做规范化（如整数化计数、6 位小数规整），不做业务推断。
* 所有阈值均为工程经验参考值，写在各自模块顶部并附说明，不冒充标准条文。
"""

from __future__ import annotations

import math
from typing import Any, Mapping

from ais.prompt_eng.errors import PromptEngError

__all__ = [
    "FIELD_ORDER",
    "FIELD_LABELS",
    "FIELD_UNITS",
    "NUMERIC_FIELDS",
    "INT_FIELDS",
    "BOOL_FIELDS",
    "ENUM_FIELDS",
    "PROCESS_IDS",
    "PROCESS_LABELS",
    "MATERIAL_IDS",
    "MATERIAL_LABELS",
    "MATERIAL_FAMILY",
    "MATERIAL_TYPICAL_PROCESSES",
    "JOIN_IDS",
    "JOIN_LABELS",
    "ENVIRONMENT_IDS",
    "ENVIRONMENT_LABELS",
    "validate_state",
    "normalize_value",
    "empty_state",
    "values_equal",
    "state_summary_line",
]

# 字段顺序即输出/差异/哈希的稳定顺序
FIELD_ORDER: tuple[str, ...] = (
    "part_name",
    "process",
    "material",
    "environment",
    "wall_thickness_mm",
    "tolerance_mm",
    "plate_thickness_mm",
    "hole_diameter_mm",
    "mounting_holes",
    "outer_diameter_mm",
    "inner_diameter_mm",
    "load_kg",
    "pressure_mpa",
    "waterproof",
    "seal_groove",
    "enclosure_openings",
    "removable",
    "permanent_join",
    "weight_target_g",
    "cost_target_cny",
    "batch_size",
    "units",
)

FIELD_LABELS: dict[str, str] = {
    "part_name": "零件名称",
    "process": "制造工艺",
    "material": "材料",
    "environment": "使用环境",
    "wall_thickness_mm": "壁厚",
    "tolerance_mm": "关键尺寸公差",
    "plate_thickness_mm": "板厚",
    "hole_diameter_mm": "孔径",
    "mounting_holes": "安装孔数量",
    "outer_diameter_mm": "外径",
    "inner_diameter_mm": "内径",
    "load_kg": "承载",
    "pressure_mpa": "工作压力",
    "waterproof": "防水要求",
    "seal_groove": "密封槽",
    "enclosure_openings": "外壳开口数量",
    "removable": "可拆卸要求",
    "permanent_join": "永久连接方式",
    "weight_target_g": "重量目标",
    "cost_target_cny": "目标成本",
    "batch_size": "批量",
    "units": "长度单位",
}

FIELD_UNITS: dict[str, str] = {
    "wall_thickness_mm": "mm",
    "tolerance_mm": "mm",
    "plate_thickness_mm": "mm",
    "hole_diameter_mm": "mm",
    "outer_diameter_mm": "mm",
    "inner_diameter_mm": "mm",
    "load_kg": "kg",
    "pressure_mpa": "MPa",
    "weight_target_g": "g",
    "cost_target_cny": "CNY",
    "batch_size": "件",
    "mounting_holes": "个",
    "enclosure_openings": "处",
    "units": "mm",
}

NUMERIC_FIELDS: tuple[str, ...] = (
    "wall_thickness_mm",
    "tolerance_mm",
    "plate_thickness_mm",
    "hole_diameter_mm",
    "outer_diameter_mm",
    "inner_diameter_mm",
    "load_kg",
    "pressure_mpa",
    "weight_target_g",
    "cost_target_cny",
)
STRICT_POSITIVE_FIELDS: tuple[str, ...] = (
    "wall_thickness_mm",
    "plate_thickness_mm",
    "hole_diameter_mm",
    "outer_diameter_mm",
    "inner_diameter_mm",
    "weight_target_g",
)
INT_FIELDS: tuple[str, ...] = ("mounting_holes", "enclosure_openings", "batch_size")
BOOL_FIELDS: tuple[str, ...] = ("waterproof", "seal_groove", "removable")

PROCESS_IDS: tuple[str, ...] = ("fdm_3d_print", "cnc_milling", "sheet_metal", "injection_molding")
PROCESS_LABELS: dict[str, str] = {
    "fdm_3d_print": "FDM 3D 打印",
    "cnc_milling": "CNC 铣削",
    "sheet_metal": "钣金折弯",
    "injection_molding": "注塑",
}

MATERIAL_IDS: tuple[str, ...] = (
    "aluminum_6061_t6",
    "steel_304",
    "steel_q235",
    "brass_c360",
    "titanium_gr5",
    "pla",
    "petg",
    "abs",
    "nylon_pa12",
)
MATERIAL_LABELS: dict[str, str] = {
    "aluminum_6061_t6": "6061-T6 铝合金",
    "steel_304": "304 不锈钢",
    "steel_q235": "Q235 碳素结构钢",
    "brass_c360": "C360 易切削黄铜",
    "titanium_gr5": "TC4 / Ti-6Al-4V 钛合金",
    "pla": "PLA（FDM 线材）",
    "petg": "PETG（FDM 线材）",
    "abs": "ABS（FDM 线材）",
    "nylon_pa12": "尼龙 PA12",
}
MATERIAL_FAMILY: dict[str, str] = {
    "aluminum_6061_t6": "metal",
    "steel_304": "metal",
    "steel_q235": "metal",
    "brass_c360": "metal",
    "titanium_gr5": "metal",
    "pla": "polymer",
    "petg": "polymer",
    "abs": "polymer",
    "nylon_pa12": "polymer",
}
# 材料与工艺的常见匹配（工程经验口径，不排除特殊工艺可行性）
MATERIAL_TYPICAL_PROCESSES: dict[str, tuple[str, ...]] = {
    "aluminum_6061_t6": ("cnc_milling", "sheet_metal"),
    "steel_304": ("cnc_milling", "sheet_metal"),
    "steel_q235": ("cnc_milling", "sheet_metal"),
    "brass_c360": ("cnc_milling",),
    "titanium_gr5": ("cnc_milling",),
    "pla": ("fdm_3d_print", "injection_molding"),
    "petg": ("fdm_3d_print", "injection_molding"),
    "abs": ("fdm_3d_print", "injection_molding"),
    "nylon_pa12": ("fdm_3d_print", "injection_molding"),
}

JOIN_IDS: tuple[str, ...] = ("welded", "bonded", "integral")
JOIN_LABELS: dict[str, str] = {"welded": "焊接", "bonded": "粘接/胶粘", "integral": "一体成型"}

ENVIRONMENT_IDS: tuple[str, ...] = ("indoor_general", "outdoor_general", "wet", "high_temp", "corrosive")
ENVIRONMENT_LABELS: dict[str, str] = {
    "indoor_general": "室内一般环境",
    "outdoor_general": "户外一般环境",
    "wet": "潮湿/涉水环境",
    "high_temp": "高温环境",
    "corrosive": "腐蚀性环境",
}

ENUM_FIELDS: dict[str, tuple[str, ...]] = {
    "process": PROCESS_IDS,
    "material": MATERIAL_IDS,
    "permanent_join": JOIN_IDS,
    "environment": ENVIRONMENT_IDS,
}


def _round6(v: float) -> float:
    out = round(float(v), 6)
    return 0.0 if out == -0.0 else out


def normalize_value(field: str, value: Any) -> Any:
    """规范化单个字段值（不改变语义）；非法值抛 ``PromptEngError(INVALID_STATE)``。"""
    if field not in FIELD_LABELS:
        raise PromptEngError("INVALID_STATE", f"未知字段：{field!r}", field=field, allowed_fields=list(FIELD_ORDER))
    if value is None:
        return None
    if field in BOOL_FIELDS:
        if not isinstance(value, bool):
            raise PromptEngError("INVALID_STATE", f"字段 {field} 必须是 bool", field=field, value=value)
        return value
    if field in INT_FIELDS:
        if isinstance(value, bool):
            raise PromptEngError("INVALID_STATE", f"字段 {field} 必须是整数（不能是 bool）", field=field, value=value)
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if not isinstance(value, int):
            raise PromptEngError("INVALID_STATE", f"字段 {field} 必须是整数", field=field, value=value)
        if field == "batch_size" and value < 1:
            raise PromptEngError("INVALID_STATE", "batch_size 必须 ≥ 1", field=field, value=value)
        if value < 0:
            raise PromptEngError("INVALID_STATE", f"字段 {field} 不能为负", field=field, value=value)
        return int(value)
    if field in NUMERIC_FIELDS:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PromptEngError("INVALID_STATE", f"字段 {field} 必须是数字", field=field, value=value)
        fv = float(value)
        if not math.isfinite(fv):
            raise PromptEngError("INVALID_STATE", f"字段 {field} 不能是 NaN/Inf", field=field, value=value)
        if field in STRICT_POSITIVE_FIELDS and fv <= 0:
            raise PromptEngError("INVALID_STATE", f"字段 {field} 必须 > 0", field=field, value=value)
        if fv < 0:
            raise PromptEngError("INVALID_STATE", f"字段 {field} 不能为负", field=field, value=value)
        return _round6(fv)
    if field == "units":
        if value != "mm":
            raise PromptEngError("INVALID_STATE", "units 只支持 'mm'", field=field, value=value)
        return "mm"
    if field == "part_name":
        if not isinstance(value, str) or not value.strip():
            raise PromptEngError("INVALID_STATE", "part_name 必须是非空字符串", field=field, value=value)
        s = value.strip()
        if len(s) > 80:
            raise PromptEngError("INVALID_STATE", "part_name 过长（>80 字符）", field=field, length=len(s))
        return s
    if field in ENUM_FIELDS:
        if not isinstance(value, str) or value not in ENUM_FIELDS[field]:
            raise PromptEngError(
                "INVALID_STATE",
                f"字段 {field} 的值 {value!r} 不在允许枚举内",
                field=field,
                value=value,
                allowed=list(ENUM_FIELDS[field]),
            )
        return value
    # 其余字段（理论上不存在）：保守拒绝
    raise PromptEngError("INVALID_STATE", f"字段 {field!r} 没有校验规则", field=field)


def validate_state(state: Any) -> dict[str, Any]:
    """校验并返回规范化后的状态副本（仅含非 None 的已知字段，按 FIELD_ORDER 排序）。

    接受空 dict（表示“什么都没指定”）。未知字段 / 非法类型 / 非法枚举一次性汇总为
    ``INVALID_STATE``（附 ``issues`` 列表）。
    """
    if not isinstance(state, Mapping):
        raise PromptEngError("INVALID_STATE", "状态必须是 JSON 对象（dict）", issues=["state must be an object"])
    issues: list[str] = []
    out: dict[str, Any] = {}
    for key in state:
        if key not in FIELD_LABELS:
            issues.append(f"unknown_field:{key}")
    for field in FIELD_ORDER:
        if field not in state:
            continue
        try:
            value = normalize_value(field, state[field])
        except PromptEngError as exc:
            issues.append(f"{exc.code}:{field}:{exc.message}")
            continue
        if value is not None:
            out[field] = value
    if issues:
        raise PromptEngError(
            "INVALID_STATE",
            "需求状态校验失败：" + "；".join(issues[:8]),
            issues=issues,
            allowed_fields=list(FIELD_ORDER),
        )
    return out


def empty_state() -> dict[str, Any]:
    return {}


def values_equal(a: Any, b: Any) -> bool:
    """严格值相等：bool 不与 int/float 混等；数字按 float 比较。"""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    return type(a) is type(b) and a == b


def state_summary_line(state: Mapping[str, Any]) -> str:
    """一行摘要（用于回退点/列表展示）。"""
    parts: list[str] = []
    if state.get("process"):
        parts.append(PROCESS_LABELS.get(state["process"], str(state["process"])))
    if state.get("material"):
        parts.append(MATERIAL_LABELS.get(state["material"], str(state["material"])))
    if state.get("wall_thickness_mm") is not None:
        parts.append(f"壁厚 {state['wall_thickness_mm']:g} mm")
    if state.get("tolerance_mm") is not None:
        parts.append(f"公差 ±{state['tolerance_mm']:g} mm")
    if state.get("mounting_holes") is not None:
        parts.append(f"安装孔 {state['mounting_holes']} 个")
    if not parts:
        return "（未解析出结构字段）"
    return "，".join(parts)
