"""C5: 多引擎注册表 / 分派（build123d 主引擎 + cadquery / openscad 次引擎）。"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from typing import Any

from ais.engines import build123d_adapter
from ais.engines.cadquery_adapter import (
    ENGINE_NAME as CADQUERY_NAME,
    execute_cadquery,
    generate_cadquery_script,
    probe_cadquery,
)
from ais.engines.contract import (
    BOUNDARY_IN_PROCESS,
    DEFAULT_EXEC_TIMEOUT_S,
    ENGINE_NAMES,
    EXECUTABLE_ENGINE_NAMES,
    HONESTY_NOTE_STATUS,
    LICENSE_BOUNDARY_BUILD123D,
    LICENSE_BUILD123D,
    EngineCapability,
    EngineExecutionResult,
)
from ais.engines.openscad_adapter import (
    ENGINE_NAME as OPENSCAD_NAME,
    execute_openscad,
    generate_openscad_script,
    probe_openscad,
)
from ais.engines.parametric_shapes import EngineParamError, expected_metrics, validate_shape_params

MODULE_NAME = "multi_engine"

BUILD123D_CAPABILITIES = {
    "step": True,
    "stl": True,
    "parametric_script": True,
    "in_process": True,
    "isolated_cli": False,
}


def probe_build123d() -> EngineCapability:
    """主引擎 build123d 的实时能力（来自既有适配器探测结果，零额外 import）。"""
    available = bool(build123d_adapter.ENGINE_AVAILABLE)
    version = build123d_adapter.ENGINE_VERSION if available else None
    return EngineCapability(
        name="build123d",
        role="primary",
        available=available,
        version=str(version) if available else None,
        license=LICENSE_BUILD123D,
        license_boundary=LICENSE_BOUNDARY_BUILD123D,
        reasons=[] if available else ["build123d_not_installed"],
        capabilities=dict(BUILD123D_CAPABILITIES),
        invocation=BOUNDARY_IN_PROCESS,
        executable=None,
        honesty_note=HONESTY_NOTE_STATUS,
    )


DEFAULT_PROBES: dict[str, Callable[[], EngineCapability]] = {
    "build123d": probe_build123d,
    "cadquery": probe_cadquery,
    "openscad": probe_openscad,
}


def probe_all_engines(probes: Mapping[str, Callable[[], EngineCapability]] | None = None) -> list[EngineCapability]:
    """按固定顺序返回全部三个引擎的能力契约。"""
    table = dict(DEFAULT_PROBES)
    if probes:
        table.update(probes)
    out: list[EngineCapability] = []
    for name in ENGINE_NAMES:
        out.append(table[name]())
    return out


def probe_engine(name: str) -> EngineCapability:
    key = (name or "").strip().lower()
    if key not in DEFAULT_PROBES:
        raise EngineParamError(
            "INVALID_ENGINE",
            f"unknown engine {name!r}; allowed: {list(ENGINE_NAMES)}",
            issues=[{"field": "engine", "code": "unknown_engine", "message": f"allowed: {list(ENGINE_NAMES)}"}],
        )
    return DEFAULT_PROBES[key]()


def generate_engine_script(engine: str, shape: str, params: Any = None) -> dict[str, Any]:
    """生成并校验参数化脚本（零子进程）；仅 openscad / cadquery 支持脚本生成。"""
    key = (engine or "").strip().lower() if isinstance(engine, str) else ""
    if key not in ENGINE_NAMES:
        raise EngineParamError(
            "INVALID_ENGINE",
            f"unknown engine {engine!r}; allowed: {list(ENGINE_NAMES)}",
            issues=[{"field": "engine", "code": "unknown_engine", "message": f"allowed: {list(ENGINE_NAMES)}"}],
        )
    if key == "build123d":
        raise EngineParamError(
            "ENGINE_SCRIPT_NOT_SUPPORTED",
            "build123d 是主引擎：参数化脚本由主建模管线（PartSpec → build123d）生成，不在本接口重复生成；"
            "本接口仅生成 OpenSCAD .scad 与 CadQuery .py 脚本。",
            issues=[{"field": "engine", "code": "not_supported", "message": "use openscad or cadquery"}],
        )
    normalized = validate_shape_params(shape, params)
    expected = expected_metrics(shape, normalized)
    if key == OPENSCAD_NAME:
        script = generate_openscad_script(shape, normalized)
        language = "scad"
        filename = "model.scad"
        validator = "scad_lexical_whitelist"
    else:
        script = generate_cadquery_script(shape, normalized)
        language = "python"
        filename = "model.py"
        validator = "python_ast_whitelist"
    return {
        "engine": key,
        "shape": shape,
        "params": normalized,
        "expected": expected,
        "script": script,
        "script_sha256": hashlib.sha256(script.encode("utf-8")).hexdigest(),
        "language": language,
        "filename": filename,
        "validator": validator,
    }


def execute_engine(
    engine: str,
    shape: str,
    params: Any = None,
    *,
    timeout_s: float | None = DEFAULT_EXEC_TIMEOUT_S,
    capability: EngineCapability | None = None,
    runner: Callable[..., Any] | None = None,
) -> EngineExecutionResult:
    """分派执行（cadquery / openscad）；build123d 走主建模管线，这里明确拒收。"""
    key = (engine or "").strip().lower() if isinstance(engine, str) else ""
    if key not in ENGINE_NAMES:
        raise EngineParamError(
            "INVALID_ENGINE",
            f"unknown engine {engine!r}; allowed: {list(ENGINE_NAMES)}",
            issues=[{"field": "engine", "code": "unknown_engine", "message": f"allowed: {list(ENGINE_NAMES)}"}],
        )
    if key not in EXECUTABLE_ENGINE_NAMES:
        raise EngineParamError(
            "EXECUTE_ENGINE_NOT_SUPPORTED",
            "build123d 是主引擎，已由主建模管线/沙箱执行；本执行接口只处理 cadquery 与 openscad。",
            issues=[{"field": "engine", "code": "not_supported", "message": f"allowed: {list(EXECUTABLE_ENGINE_NAMES)}"}],
        )
    cap = capability if capability is not None else DEFAULT_PROBES[key]()
    if key == OPENSCAD_NAME:
        return execute_openscad(shape, params, timeout_s=timeout_s, capability=cap, runner=runner)
    return execute_cadquery(shape, params, timeout_s=timeout_s, capability=cap, runner=runner)


__all__ = [
    "BUILD123D_CAPABILITIES",
    "CADQUERY_NAME",
    "DEFAULT_PROBES",
    "MODULE_NAME",
    "OPENSCAD_NAME",
    "execute_engine",
    "generate_engine_script",
    "probe_all_engines",
    "probe_build123d",
    "probe_engine",
]
