"""Phase 2 模块 E：AI 工程设计顾问（Engineering Advisor）MVP。

对外导出：
  * 材料密度与机械参考库 —— ``ais.engineering.materials``
  * 真实几何工程计算与制造性检查器 —— ``ais.engineering.advisor``

设计红线（用户总规范 模块 E）：
  「对于需要精确计算的项目，必须调用实际计算或仿真工具。所有分析都应显示
  依据、假设和不确定性。」

  * 质量/质心/包络/孔/壁厚等全部来自真实 B-rep（build123d/OCCT）或三角网格
    （trimesh）实测，或来自调用方提供的实测 ``measurement``；绝不编造数字。
  * 材料密度是**典型参考值，实际批号有波动**，逐条带区间不确定度与来源说明。
  * 未实现的能力（FEA 应力、装配干涉、成本报价）统一返回
    ``status="unavailable"`` 并写明「待后续阶段接入真实 …数据源」，不伪造数字。
"""

from __future__ import annotations

from ais.engineering.advisor import (
    CNC_DEEP_HOLE_RATIO,
    CNC_REFERENCE_ENVELOPE_MM,
    FDM_DESKTOP_BUILD_VOLUME_MM,
    FDM_INFILL_DEFAULT,
    FDM_MIN_WALL_MM,
    FDM_OVERHANG_ANGLE_DEG,
    FDM_RECOMMENDED_WALL_MM,
    FDM_SHELL_THICKNESS_MM,
    FDM_SMALL_HOLE_MM,
    IMPLEMENTED_PROCESSES,
    NOT_IMPLEMENTED_ITEMS,
    PROCESS_IDS,
    analyze,
    resolve_process,
)
from ais.engineering.materials import (
    MATERIAL_DISCLAIMER,
    MATERIALS,
    get_material,
    list_materials,
    materials_document,
)

__all__ = [
    "CNC_DEEP_HOLE_RATIO",
    "CNC_REFERENCE_ENVELOPE_MM",
    "FDM_DESKTOP_BUILD_VOLUME_MM",
    "FDM_INFILL_DEFAULT",
    "FDM_MIN_WALL_MM",
    "FDM_OVERHANG_ANGLE_DEG",
    "FDM_RECOMMENDED_WALL_MM",
    "FDM_SHELL_THICKNESS_MM",
    "FDM_SMALL_HOLE_MM",
    "IMPLEMENTED_PROCESSES",
    "MATERIALS",
    "MATERIAL_DISCLAIMER",
    "NOT_IMPLEMENTED_ITEMS",
    "PROCESS_IDS",
    "analyze",
    "get_material",
    "list_materials",
    "materials_document",
    "resolve_process",
]
