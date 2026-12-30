"""CADEngineAdapter protocol, shared result types and unified error codes.

See docs/ARCHITECTURE.md §4 and §4.2.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal, Protocol

# Unified error codes (§4.2)
ENGINE_UNAVAILABLE = "ENGINE_UNAVAILABLE"
SYNTAX_ERROR = "SYNTAX_ERROR"
IMPORT_BLOCKED = "IMPORT_BLOCKED"
EXEC_TIMEOUT = "EXEC_TIMEOUT"
EXEC_CPU_LIMIT = "EXEC_CPU_LIMIT"
EXEC_MEMORY_LIMIT = "EXEC_MEMORY_LIMIT"
EXEC_FSIZE_LIMIT = "EXEC_FSIZE_LIMIT"
EXEC_FS_BLOCKED = "EXEC_FS_BLOCKED"
EXEC_NETWORK_BLOCKED = "EXEC_NETWORK_BLOCKED"
EXEC_SUBPROCESS_BLOCKED = "EXEC_SUBPROCESS_BLOCKED"
EXEC_CRASH = "EXEC_CRASH"
GEOMETRY_EMPTY = "GEOMETRY_EMPTY"
GEOMETRY_INVALID = "GEOMETRY_INVALID"
DIMENSION_MISMATCH = "DIMENSION_MISMATCH"
EXPORT_FAILED = "EXPORT_FAILED"
LLM_ERROR = "LLM_ERROR"
LLM_BUDGET_EXCEEDED = "LLM_BUDGET_EXCEEDED"
SANDBOX_STATIC_REJECTED = "SANDBOX_STATIC_REJECTED"

ALL_ERROR_CODES = [
    ENGINE_UNAVAILABLE,
    SYNTAX_ERROR,
    IMPORT_BLOCKED,
    EXEC_TIMEOUT,
    EXEC_CPU_LIMIT,
    EXEC_MEMORY_LIMIT,
    EXEC_FSIZE_LIMIT,
    EXEC_FS_BLOCKED,
    EXEC_NETWORK_BLOCKED,
    EXEC_SUBPROCESS_BLOCKED,
    EXEC_CRASH,
    GEOMETRY_EMPTY,
    GEOMETRY_INVALID,
    DIMENSION_MISMATCH,
    EXPORT_FAILED,
    LLM_ERROR,
    LLM_BUDGET_EXCEEDED,
    SANDBOX_STATIC_REJECTED,
]


@dataclass
class CheckResult:
    id: str
    title: str
    status: Literal["pass", "fail", "warning", "not_applicable"]
    severity: Literal["gate", "warning"]
    expected: Any = None
    actual: Any = None
    tolerance: float | None = None
    method: str = ""
    approximate: bool = False
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "CheckResult":
        return cls(**d)


@dataclass
class MeasurementReport:
    step_path: str
    solid_count: int
    shape_valid: bool
    shell_count: int
    shells_manifold: bool
    volume: float
    area: float
    bbox_min: list[float]
    bbox_max: list[float]
    bbox_size: list[float]
    cylinders: list[dict[str, Any]] = field(default_factory=list)
    holes: list[dict[str, Any]] = field(default_factory=list)
    bosses: list[dict[str, Any]] = field(default_factory=list)
    fillet_radii: list[float] = field(default_factory=list)
    fillet_face_count: int = 0
    wall: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "MeasurementReport":
        return cls(**d)


@dataclass
class ValidationReport:
    kind: str
    path: str
    ok: bool
    errors: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BuildResult:
    ok: bool
    error_code: str | None = None
    message: str = ""
    traceback_excerpt: str = ""
    step_path: str | None = None
    stl_path: str | None = None
    model_volume: float | None = None
    model_area: float | None = None
    model_bbox_size: list[float] | None = None
    duration_s: float = 0.0
    raw_result: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParamSpec:
    name: str
    default: float


class CADEngineAdapter(Protocol):
    name: str
    version: str
    capabilities: dict[str, bool]

    def build(self, script: str, params: dict, workdir: str) -> BuildResult: ...

    def measure(self, step_path: str) -> MeasurementReport: ...

    def export(self, step_path: str, formats: list[str], workdir: str) -> dict[str, str]: ...

    def validate(self, artifact_path: str, kind: Literal["step", "stl", "dxf"]) -> ValidationReport: ...

    def param_schema(self, script: str) -> list[ParamSpec]: ...

    def render_preview(self, stl_path: str, out_png: str) -> bool: ...
