"""选项 B 第三棒：常见机械零件参数化模板库（本地、零新依赖、零外呼）。

对外导出：
  * 目录元数据与参数校验 —— ``ais.templates.catalog``
  * 真实 build123d 建模 / 解析对照 / STEP-STL 导出 —— ``ais.templates.builders``

用法示例::

    from ais.templates import build_template, export_step_bytes, analytic_geometry

    res = build_template("shaft_stepped")            # 默认参数真建模 + 实测包围盒/体积
    res = build_template("u_bracket", {"width": 80})  # 部分改参，其余用目录默认值
    res = build_template("pulley_grooved", {"od": 2})  # 越界 → 结构化错误，绝不静默修数
    step = export_step_bytes("spacer_standoff")       # 真实 STEP 字节
"""

from __future__ import annotations

from ais.templates.builders import (
    BBOX_TOLERANCE_MM,
    VOLUME_REL_TOLERANCE,
    TemplateError,
    analytic_geometry,
    build_shape,
    build_template,
    export_step_bytes,
    export_stl_bytes,
)
from ais.templates.catalog import (
    EXPECTED_SOLID_COUNT,
    PROCESS_TAG_LABELS,
    TEMPLATES,
    TEMPLATE_DISCLAIMER,
    TEMPLATE_SCHEMA_VERSION,
    default_params,
    get_template,
    list_templates,
    template_ids,
    templates_document,
    validate_params,
)

__all__ = [
    "BBOX_TOLERANCE_MM",
    "EXPECTED_SOLID_COUNT",
    "PROCESS_TAG_LABELS",
    "TEMPLATES",
    "TEMPLATE_DISCLAIMER",
    "TEMPLATE_SCHEMA_VERSION",
    "TemplateError",
    "VOLUME_REL_TOLERANCE",
    "analytic_geometry",
    "build_shape",
    "build_template",
    "default_params",
    "export_step_bytes",
    "export_stl_bytes",
    "get_template",
    "list_templates",
    "template_ids",
    "templates_document",
    "validate_params",
]
