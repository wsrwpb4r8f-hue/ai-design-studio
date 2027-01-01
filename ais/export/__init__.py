"""选项 B 第二棒：GLB（glTF 2.0 Binary）3D 导出。

对外导出：
  * ``export_glb`` —— 按后缀分派（``.step/.stp`` 走 build123d/OCCT 三角化，
    ``.stl`` 走 trimesh 网格），导出规范 glTF 2.0 二进制 ``.glb``；
  * ``export_glb_from_step`` / ``export_glb_from_stl`` / ``export_glb_from_mesh`` /
    ``write_glb_file`` —— 显式来源的导出入口；
  * ``GlbExportError`` —— 结构化失败（缺文件 / 空文件 / 坏几何 / 空网格 / 未知材质等），
    绝不返回假立方体；
  * ``MATERIAL_PRESETS`` / ``resolve_material`` —— PBR ``metallicRoughness`` 材质预设
    （真实材料参考值，见 ``ais.export.glb`` 模块文档）。

纯 stdlib 写入器 + 仓库既有依赖（``numpy`` / ``trimesh`` / ``build123d``），零新依赖。
"""

from __future__ import annotations

from ais.export.glb import (
    DEFAULT_ANGULAR_TOLERANCE_RAD,
    DEFAULT_LINEAR_TOLERANCE_MM,
    DEFAULT_MATERIAL,
    DEFAULT_UNIT_SCALE,
    GLB_MAGIC,
    GLB_MEDIA_TYPE,
    GLB_VERSION,
    MATERIAL_PRESETS,
    PbrMaterialPreset,
    GlbExportError,
    GlbExportResult,
    export_glb,
    export_glb_from_mesh,
    export_glb_from_step,
    export_glb_from_stl,
    resolve_material,
    write_glb_file,
)

__all__ = [
    "DEFAULT_ANGULAR_TOLERANCE_RAD",
    "DEFAULT_LINEAR_TOLERANCE_MM",
    "DEFAULT_MATERIAL",
    "DEFAULT_UNIT_SCALE",
    "GLB_MAGIC",
    "GLB_MEDIA_TYPE",
    "GLB_VERSION",
    "MATERIAL_PRESETS",
    "GlbExportError",
    "GlbExportResult",
    "PbrMaterialPreset",
    "export_glb",
    "export_glb_from_mesh",
    "export_glb_from_step",
    "export_glb_from_stl",
    "resolve_material",
    "write_glb_file",
]
