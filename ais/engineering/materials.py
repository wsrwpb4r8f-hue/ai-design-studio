"""Phase 2 模块 E：材料密度与机械参考库（典型参考值，实际批号有波动）。

每条材料写明：
  * ``density_g_cm3``            典型密度 (g/cm³)
  * ``density_range_g_cm3``      [min, max] 密度不确定度区间 (g/cm³)
  * ``density_uncertainty``      不确定度说明
  * ``reference_source``         参考来源说明（公开手册/厂商数据表常见口径；离线未联网复核批号）
  * ``typical_processes``        典型工艺：``cnc_milling`` / ``fdm_3d_print``（与 advisor 的 process id 一致）
  * ``advantages`` / ``limitations`` / ``typical_uses``  简短优缺点与常见用途
  * ``disclaimer``               统一声明：典型参考值，实际批号有波动

⚠️ 本库是**工程设计初估用的典型参考值**，不是材料证书或设计许用值，也不含
温度/湿度/填充率修正；任何承力/安全关键设计必须按实际批号材料数据表复核。
"""

from __future__ import annotations

import copy
from typing import Any

MATERIAL_DISCLAIMER = "典型参考值，实际批号有波动；不构成材料证书或设计许用值。"

_SOURCE_COMMON = (
    "公开工程材料手册/厂商数据表常见典型值口径（离线整理，未联网逐条复核具体批号实测值）；"
    "密度随合金成分、状态（如 T6/H2）、填充/改性、温湿度与批号波动"
)

MATERIALS: list[dict[str, Any]] = [
    {
        "id": "aluminum_6061_t6",
        "name": "6061-T6 铝合金",
        "name_en": "Aluminum 6061-T6",
        "category": "metal",
        "density_g_cm3": 2.70,
        "density_range_g_cm3": [2.68, 2.73],
        "density_uncertainty": "约 ±0.02 g/cm³（≈±0.8%），区间 [2.68, 2.73] g/cm³",
        "reference_source": _SOURCE_COMMON + "；6061-T6 常见数据表口径 2.70 g/cm³",
        "typical_processes": ["cnc_milling"],
        "processes_note": "典型工艺：CNC 铣削/车削；可阳极氧化、焊接（焊后强度下降）",
        "advantages": ["密度低、比强度好", "切削加工性好、尺寸稳定", "耐蚀性较好、可阳极氧化上色"],
        "limitations": ["硬度/强度低于钢", "焊接热影响区软化明显", "弹性模量约 69 GPa，刚性不如钢"],
        "typical_uses": ["安装板/支架", "设备壳体与面板", "夹具、散热件、轻量化结构件"],
        "disclaimer": MATERIAL_DISCLAIMER,
    },
    {
        "id": "steel_304",
        "name": "304 不锈钢",
        "name_en": "Stainless Steel 304",
        "category": "metal",
        "density_g_cm3": 8.00,
        "density_range_g_cm3": [7.90, 8.05],
        "density_uncertainty": "约 ±0.05 g/cm³（≈±0.6%），区间 [7.90, 8.05] g/cm³",
        "reference_source": _SOURCE_COMMON + "；304/SUS304 常见数据表口径 7.93–8.00 g/cm³，本库取 8.00 g/cm³",
        "typical_processes": ["cnc_milling"],
        "processes_note": "典型工艺：CNC 车/铣、拉丝/抛光；可焊接（需控碳化物析出）",
        "advantages": ["耐蚀性优良", "强度与韧性好", "卫生级，适合食品/医疗接触"],
        "limitations": ["加工硬化明显、刀具磨损快", "密度大、同体积重于铝约 3 倍", "导热差，切削易积热"],
        "typical_uses": ["法兰、轴套、接头", "食品/医疗/化工零件", "耐磨蚀结构件"],
        "disclaimer": MATERIAL_DISCLAIMER,
    },
    {
        "id": "steel_q235",
        "name": "Q235 碳素结构钢",
        "name_en": "Carbon Steel Q235",
        "category": "metal",
        "density_g_cm3": 7.85,
        "density_range_g_cm3": [7.80, 7.87],
        "density_uncertainty": "约 ±0.03 g/cm³（≈±0.4%），区间 [7.80, 7.87] g/cm³",
        "reference_source": _SOURCE_COMMON + "；碳素结构钢常见口径 7.85 g/cm³",
        "typical_processes": ["cnc_milling"],
        "processes_note": "典型工艺：CNC 铣削、钣金折弯、焊接；需喷漆/镀锌防锈",
        "advantages": ["价格低、供应广", "焊接性与塑性好", "强度满足一般结构"],
        "limitations": ["易生锈，必须表面处理", "强度/耐蚀不如合金钢与不锈钢", "重（密度约为铝的 2.9 倍）"],
        "typical_uses": ["支架、底座、机架", "焊接结构件", "钣金外壳与工装"],
        "disclaimer": MATERIAL_DISCLAIMER,
    },
    {
        "id": "brass_c360",
        "name": "C360 易切削黄铜",
        "name_en": "Free-cutting Brass C360",
        "category": "metal",
        "density_g_cm3": 8.50,
        "density_range_g_cm3": [8.44, 8.60],
        "density_uncertainty": "约 ±0.08 g/cm³（≈±0.9%），区间 [8.44, 8.60] g/cm³",
        "reference_source": _SOURCE_COMMON + "；C36000 易切削黄铜常见口径 8.50 g/cm³",
        "typical_processes": ["cnc_milling"],
        "processes_note": "典型工艺：CNC 车/铣（切削性极好）、攻丝、滚花",
        "advantages": ["切削性极佳、断屑好", "导电导热好", "耐大气/水腐蚀，可镀镍"],
        "limitations": ["密度大、成本高于钢", "含铅牌号不适合食品/饮用水长期接触", "高温强度下降"],
        "typical_uses": ["阀件、接头、喷嘴", "仪表小零件、导电端子", "装饰与紧固件"],
        "disclaimer": MATERIAL_DISCLAIMER,
    },
    {
        "id": "titanium_gr5",
        "name": "TC4 / Ti-6Al-4V 钛合金（Gr5）",
        "name_en": "Titanium Ti-6Al-4V (Grade 5)",
        "category": "metal",
        "density_g_cm3": 4.43,
        "density_range_g_cm3": [4.40, 4.51],
        "density_uncertainty": "约 ±0.05 g/cm³（≈±1.1%），区间 [4.40, 4.51] g/cm³",
        "reference_source": _SOURCE_COMMON + "；Ti-6Al-4V 常见口径 4.43–4.51 g/cm³，本库取 4.43 g/cm³",
        "typical_processes": ["cnc_milling"],
        "processes_note": "典型工艺：CNC 铣/车（低速大冷却）、线切割；可阳极氧化",
        "advantages": ["比强度极高", "耐蚀性优异（含海水/体液）", "耐高温、耐疲劳"],
        "limitations": ["难加工：导热差、刀具磨损快、易粘刀", "原料与加工成本高", "焊接需惰性气氛保护"],
        "typical_uses": ["航空/航天结构件", "医疗植入与器械", "高端紧固件、赛车零件"],
        "disclaimer": MATERIAL_DISCLAIMER,
    },
    {
        "id": "pla",
        "name": "PLA（FDM 3D 打印）",
        "name_en": "Polylactic Acid (PLA)",
        "category": "polymer",
        "density_g_cm3": 1.24,
        "density_range_g_cm3": [1.20, 1.28],
        "density_uncertainty": "约 ±0.04 g/cm³（≈±3%）；打印件实际表观密度还受填充率/壁数影响（见质量估算）",
        "reference_source": _SOURCE_COMMON + "；PLA 线材/树脂常见口径 1.21–1.25 g/cm³，本库取 1.24 g/cm³",
        "typical_processes": ["fdm_3d_print"],
        "processes_note": "典型工艺：FDM 熔融沉积 3D 打印（喷嘴 0.4 mm、热床约 60 ℃）",
        "advantages": ["易打印、翘曲小", "气味小、适合室内", "细节还原好、价格低"],
        "limitations": ["耐热差（约 50–60 ℃ 开始软化）", "较脆、抗冲击一般", "耐候/耐水差，不宜长期户外或承力"],
        "typical_uses": ["外观原型、装配验证", "桌面夹具、治具", "展示模型、非承力外壳"],
        "disclaimer": MATERIAL_DISCLAIMER,
    },
    {
        "id": "petg",
        "name": "PETG（FDM 3D 打印）",
        "name_en": "PETG",
        "category": "polymer",
        "density_g_cm3": 1.27,
        "density_range_g_cm3": [1.23, 1.31],
        "density_uncertainty": "约 ±0.04 g/cm³（≈±3%）；打印件实际表观密度还受填充率/壁数影响",
        "reference_source": _SOURCE_COMMON + "；PETG 线材常见口径 1.23–1.29 g/cm³，本库取 1.27 g/cm³",
        "typical_processes": ["fdm_3d_print"],
        "processes_note": "典型工艺：FDM 3D 打印（喷嘴 240–250 ℃、热床 70–80 ℃）",
        "advantages": ["韧性优于 PLA", "耐湿/耐化学性较好", "层间结合好、不易翘曲"],
        "limitations": ["易拉丝、需调回抽", "较黏热床、首层需留间隙", "表面易刮花"],
        "typical_uses": ["功能原型", "外壳、支架、卡扣", "容器与防水件"],
        "disclaimer": MATERIAL_DISCLAIMER,
    },
    {
        "id": "abs",
        "name": "ABS（FDM 3D 打印）",
        "name_en": "ABS",
        "category": "polymer",
        "density_g_cm3": 1.04,
        "density_range_g_cm3": [1.01, 1.08],
        "density_uncertainty": "约 ±0.035 g/cm³（≈±3.4%）；打印件实际表观密度还受填充率/壁数影响",
        "reference_source": _SOURCE_COMMON + "；ABS 常见口径 1.04–1.06 g/cm³，本库取 1.04 g/cm³",
        "typical_processes": ["fdm_3d_print"],
        "processes_note": "典型工艺：FDM 3D 打印（喷嘴 230–250 ℃、热床 100–110 ℃、需封闭腔体与通风）",
        "advantages": ["抗冲击韧性好", "耐热优于 PLA", "可打磨、可丙酮抛光"],
        "limitations": ["翘曲收缩明显、需封闭腔体", "打印气味需通风", "耐紫外/耐候一般"],
        "typical_uses": ["手板外壳", "功能件与工装", "汽车/家电原型"],
        "disclaimer": MATERIAL_DISCLAIMER,
    },
    {
        "id": "nylon_pa12",
        "name": "PA12 尼龙（FDM/SLS 3D 打印）",
        "name_en": "Nylon PA12",
        "category": "polymer",
        "density_g_cm3": 1.01,
        "density_range_g_cm3": [0.97, 1.10],
        "density_uncertainty": "约 ±0.06 g/cm³（≈±6%）；粉末烧结件与线材件、吸湿状态差异较大",
        "reference_source": _SOURCE_COMMON + "；PA12 粉末/线材常见口径 0.95–1.08 g/cm³，本库取 1.01 g/cm³",
        "typical_processes": ["fdm_3d_print"],
        "processes_note": "典型工艺：SLS 激光烧结或 FDM 打印（需干燥保存与低翘曲参数）",
        "advantages": ["耐磨、耐疲劳、韧性高", "可做卡扣/活页/齿轮", "耐油耐化学性较好"],
        "limitations": ["易吸湿，需干燥保存", "打印易翘曲、尺寸偏移", "密度不确定度比其他材料大"],
        "typical_uses": ["齿轮、卡扣、活页", "耐磨结构件", "管路/接头原型"],
        "disclaimer": MATERIAL_DISCLAIMER,
    },
]

_BY_ID: dict[str, dict[str, Any]] = {m["id"]: m for m in MATERIALS}

PROCESS_LABELS: dict[str, str] = {
    "fdm_3d_print": "FDM 3D 打印",
    "cnc_milling": "CNC 铣削",
}


def list_materials() -> list[dict[str, Any]]:
    """Return a deep copy of the material library (ordered list)."""
    return copy.deepcopy(MATERIALS)


def get_material(material_id: str | None) -> dict[str, Any] | None:
    """Look up one material by id (case-insensitive, trimmed). Returns a copy or None."""
    if not isinstance(material_id, str):
        return None
    key = material_id.strip().lower()
    m = _BY_ID.get(key)
    return copy.deepcopy(m) if m is not None else None


def material_ids() -> list[str]:
    return list(_BY_ID)


def materials_document() -> dict[str, Any]:
    """JSON-serializable payload for ``GET /api/v2/engineering/materials``."""
    return {
        "schema_version": "1.0",
        "module": "engineering_materials",
        "title": "材料密度与机械参考库（Phase 2 模块 E）",
        "disclaimer": MATERIAL_DISCLAIMER,
        "note": "所有密度为工程设计初估用的典型参考值，实际批号有波动；"
        "质量估算的区间来自每条材料的 density_range_g_cm3。",
        "count": len(MATERIALS),
        "process_labels": dict(PROCESS_LABELS),
        "materials": list_materials(),
    }


__all__ = [
    "MATERIALS",
    "MATERIAL_DISCLAIMER",
    "PROCESS_LABELS",
    "get_material",
    "list_materials",
    "material_ids",
    "materials_document",
]
