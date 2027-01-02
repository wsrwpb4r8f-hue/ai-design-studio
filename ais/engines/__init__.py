"""CAD engine adapters: build123d 主引擎 + C5 多引擎契约（CadQuery / OpenSCAD）。"""

from ais.engines.base import (
    BuildResult,
    CADEngineAdapter,
    CheckResult,
    MeasurementReport,
    ParamSpec,
    ValidationReport,
)
from ais.engines.build123d_adapter import ENGINE_AVAILABLE, ENGINE_VERSION, Build123dAdapter
from ais.engines.contract import EngineCapability, EngineExecutionResult

__all__ = [
    "Build123dAdapter",
    "BuildResult",
    "CADEngineAdapter",
    "CheckResult",
    "ENGINE_AVAILABLE",
    "ENGINE_VERSION",
    "EngineCapability",
    "EngineExecutionResult",
    "MeasurementReport",
    "ParamSpec",
    "ValidationReport",
]
