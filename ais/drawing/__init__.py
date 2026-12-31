"""2D engineering drawing export (Phase 2b prototype).

Public API::

    from ais.drawing import export_drawing, DrawingOptions

See :mod:`ais.drawing.export_2d` for the pipeline and its documented limits.
"""

from ais.drawing.export_2d import (
    DXF_VERSION,
    LAYER_ANNOTATION,
    LAYER_DIMENSIONS,
    LAYER_HIDDEN,
    LAYER_SECTION,
    LAYER_SHEET,
    LAYER_TITLE_BLOCK,
    LAYER_VISIBLE,
    DrawingError,
    DrawingOptions,
    DrawingResult,
    OptionalDependencyError,
    build_solid_from_spec,
    export_drawing,
    summarize_dxf,
)

__all__ = [
    "DXF_VERSION",
    "LAYER_ANNOTATION",
    "LAYER_DIMENSIONS",
    "LAYER_HIDDEN",
    "LAYER_SECTION",
    "LAYER_SHEET",
    "LAYER_TITLE_BLOCK",
    "LAYER_VISIBLE",
    "DrawingError",
    "DrawingOptions",
    "DrawingResult",
    "OptionalDependencyError",
    "build_solid_from_spec",
    "export_drawing",
    "summarize_dxf",
]
