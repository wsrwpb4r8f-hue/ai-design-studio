"""Phase 3 第一棒：装配体干涉检查 + 二维工程图 SVG + BOM 物料清单。

对外导出：
  * ``AssemblyPart`` / ``check_interference`` —— 两级真实干涉检测（AABB 预筛 +
    build123d/OCCT B-rep 求交与最小距离），见 ``ais.assembly.interference``
  * ``generate_drawing_svg`` —— 真实 B-rep 投影三视图 + 自动尺寸标注 + 标题栏 SVG，
    见 ``ais.assembly.drawing_svg``
  * ``build_bom`` / ``bom_to_json`` / ``bom_to_csv`` —— 结构化 BOM（JSON / CSV），
    见 ``ais.assembly.bom``
  * ``ToleranceDimension`` / ``ToleranceInputError`` / ``analyze_tolerance_stack`` /
    ``get_iso_fit`` / ``list_iso_fits`` / ``iso_fits_document`` —— 选项 B 第七棒：
    1D 公差尺寸链栈（Worst-Case + RSS）与 ISO 286 常用配合参考表，见 ``ais.assembly.tolerance``
  * ``run_demo_pipeline`` —— 3 件同轴装配体端到端串联示例（干涉/BOM/公差栈/爆炸图+Blender 包/GLB），
    见 ``ais.assembly.demo_pipeline``

红线：零假渲染、零假数值。
  * 干涉体积 / 间隙来自真实 ``build123d`` / OCCT B-rep 布尔求交与最小距离；
  * 二维工程图来自真实 ``build123d.drawing_view``（OCCT HLR）投影边线；
  * 缺 STEP / 缺几何 / 未知材料一律诚实 ``unavailable`` / ``incomplete``，绝不报
    0 干涉或 0 g 冒充通过。
"""

from __future__ import annotations

from ais.assembly.bom import BOM_CSV_COLUMNS, bom_to_csv, bom_to_json, build_bom
from ais.assembly.drawing_svg import (
    DrawingSvgError,
    generate_drawing_svg,
    write_svg_file,
)
from ais.assembly.interference import (
    AABB_TOLERANCE_MM,
    CONTACT_TOLERANCE_MM,
    OVERLAP_VOLUME_THRESHOLD_MM3,
    AssemblyPart,
    check_interference,
)
from ais.assembly.tolerance import (
    ISO_286_SOURCE_NOTE,
    ToleranceDimension,
    ToleranceInputError,
    analyze_tolerance_stack,
    get_iso_fit,
    iso_fits_document,
    list_iso_fits,
    query_iso_fits,
)

__all__ = [
    "AABB_TOLERANCE_MM",
    "BOM_CSV_COLUMNS",
    "AssemblyPart",
    "CONTACT_TOLERANCE_MM",
    "DrawingSvgError",
    "ISO_286_SOURCE_NOTE",
    "OVERLAP_VOLUME_THRESHOLD_MM3",
    "ToleranceDimension",
    "ToleranceInputError",
    "analyze_tolerance_stack",
    "bom_to_csv",
    "bom_to_json",
    "build_bom",
    "check_interference",
    "generate_drawing_svg",
    "get_iso_fit",
    "iso_fits_document",
    "list_iso_fits",
    "query_iso_fits",
    "write_svg_file",
]
