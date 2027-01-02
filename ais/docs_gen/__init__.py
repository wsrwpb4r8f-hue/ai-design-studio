"""D4 工程文档补齐（模块 K）：5 项确定性、离线、零新依赖的工程文档生成器。

  * 剖视图 SVG —— ``generate_section_view_svg``（真实 STEP B-rep 平面切割 + 45° 剖面线 + 标注）
  * 局部放大图 SVG —— ``generate_detail_view_svg``（圆盘数学裁剪 + 放大圆框 + 真实尺寸标注）
  * 装配说明 Markdown —— ``generate_assembly_guide``（真实装配体干涉 / BOM / 公差链）
  * 设计说明书 Markdown —— ``generate_design_report``（几何实测 / 知识库机检 / 可选成本与解析应力参考）
  * 加工建议 Markdown + JSON —— ``generate_dfm_advice``（FDM / CNC / 钣金 + 知识库联动）

红线：零假数值、零外呼、零密钥、零本机路径；不修改任何受保护文件。
"""

from __future__ import annotations

from ais.docs_gen.assembly_guide import generate_assembly_guide
from ais.docs_gen.design_report import generate_design_report
from ais.docs_gen.detail_view import generate_detail_view_svg, write_detail_svg
from ais.docs_gen.dfm_advice import generate_dfm_advice
from ais.docs_gen.errors import DocsGenError
from ais.docs_gen.section_view import generate_section_view_svg, write_section_svg

__all__ = [
    "DocsGenError",
    "generate_assembly_guide",
    "generate_design_report",
    "generate_detail_view_svg",
    "generate_dfm_advice",
    "generate_section_view_svg",
    "write_detail_svg",
    "write_section_svg",
]
