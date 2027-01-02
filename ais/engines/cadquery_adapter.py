"""C5: CadQuery 次引擎适配器（Apache-2.0，可选进程内 Python 库；C5 绝不强装）。

探测（只读、绝不安装）：
  * ``importlib.util.find_spec("cadquery")`` 为 None → ``available=false``，
    ``reasons=["cadquery_not_installed"]``；
  * 已安装 → 只用 ``importlib.metadata.version("cadquery")`` 读版本（不触发重型 import）。

脚本生成（零子进程）：
  * :func:`generate_cadquery_script` 用**已严格校验的纯数值参数**生成标准 CadQuery 参数化脚本
    （box / cylinder / mounting_plate），生成后立即做 ``ast.parse`` 语法校验 +
    :func:`validate_cadquery_script` 静态安全校验（只允许白名单 import 与调用）。

真实执行（仅当本机已装 CadQuery 且调用方显式要求执行）：
  * :func:`execute_cadquery` 在独立临时目录用 ``python -I -B script.py`` 隔离执行 → 导出
    ``part.step`` → **用 build123d 回读 STEP** 测包围盒/体积 → 与解析期望对比（包围盒 ≤0.05 mm、
    体积相对误差 ≤0.1%），不符诚实报错（绝不假成功）。
  * 未安装时诚实返回 ``status="unavailable"`` + 已校验的脚本文本，**绝不冒充已运行**。
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import importlib.metadata
import importlib.util
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Mapping
from typing import Any

from ais.engines.contract import (
    BOUNDARY_IN_PROCESS,
    DEFAULT_EXEC_TIMEOUT_S,
    HONESTY_NOTE_EXECUTE,
    HONESTY_NOTE_STATUS,
    LICENSE_BOUNDARY_CADQUERY,
    LICENSE_CADQUERY,
    EngineCapability,
    EngineExecutionResult,
    SubprocessOutcome,
    minimal_subprocess_env,
    run_isolated_subprocess,
    validate_timeout,
)
from ais.engines.parametric_shapes import (
    BBOX_TOL_CADQUERY_MM,
    VOLUME_REL_TOL_CADQUERY,
    EngineParamError,
    compare_geometry,
    expected_metrics,
    validate_shape_params,
)

ENGINE_NAME = "cadquery"
REASON_NOT_INSTALLED = "cadquery_not_installed"

ALLOWED_IMPORT_MODULES = frozenset({"__future__", "cadquery", "json", "math", "os"})
FORBIDDEN_CALL_NAMES = frozenset({"eval", "exec", "compile", "__import__", "open", "input"})
FORBIDDEN_OS_ATTRS = frozenset({"system", "popen", "execv", "execve", "execl", "spawnv", "fork"})

CADQUERY_CAPABILITIES = {
    "step": True,
    "stl": False,
    "parametric_script": True,
    "in_process": True,
    "isolated_cli": False,
}

_CQ_TEMPLATE = '''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI Design Studio - C5 CadQuery parametric script (generated from validated numeric parameters).

Engine boundary: CadQuery is an optional in-process Apache-2.0 library (not installed by this repo).
This script is generated and statically validated; it only produces a STEP when CadQuery is installed.
"""
from __future__ import annotations

import json
import os

SHAPE = @@SHAPE@@
PARAMS = @@PARAMS@@
STEP_FILENAME = "part.step"


def build_shape(cq):
    if SHAPE == "box":
        return cq.Workplane("XY").box(PARAMS["length"], PARAMS["width"], PARAMS["height"])
    if SHAPE == "cylinder":
        return cq.Workplane("XY").cylinder(PARAMS["height"], PARAMS["radius"])
    if SHAPE == "mounting_plate":
        length = PARAMS["plate_length"]
        width = PARAMS["plate_width"]
        thickness = PARAMS["thickness"]
        hole_d = PARAMS["hole_diameter"]
        margin = PARAMS["margin"]
        plate = cq.Workplane("XY").box(length, width, thickness)
        return (
            plate.faces(">Z")
            .workplane()
            .rect(length - 2.0 * margin, width - 2.0 * margin, forConstruction=True)
            .vertices()
            .hole(hole_d)
        )
    raise ValueError("unsupported shape: %r" % (SHAPE,))


def main():
    import cadquery as cq

    here = os.path.dirname(os.path.abspath(__file__))
    result = build_shape(cq)
    step_path = os.path.join(here, STEP_FILENAME)
    cq.exporters.export(result, step_path)
    info = {"shape": SHAPE, "params": PARAMS, "step": STEP_FILENAME}
    try:
        solid = result.val()
        bb = solid.BoundingBox()
        info["bbox_size"] = [bb.xlen, bb.ylen, bb.zlen]
        info["volume_mm3"] = solid.Volume()
    except Exception:
        pass
    print("AIS_CADQUERY_RESULT " + json.dumps(info, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _default_version(dist_name: str) -> str | None:
    return importlib.metadata.version(dist_name)


def probe_cadquery(
    *,
    finder: Callable[[str], Any] | None = None,
    version_getter: Callable[[str], str | None] | None = None,
) -> EngineCapability:
    """只读探测本机是否已安装 CadQuery（绝不安装、绝不重型 import）。"""
    find = finder if finder is not None else importlib.util.find_spec
    try:
        spec = find("cadquery")
    except Exception:
        spec = None
    if spec is None:
        return EngineCapability(
            name=ENGINE_NAME,
            role="secondary",
            available=False,
            version=None,
            license=LICENSE_CADQUERY,
            license_boundary=LICENSE_BOUNDARY_CADQUERY,
            reasons=[REASON_NOT_INSTALLED],
            capabilities=dict(CADQUERY_CAPABILITIES),
            invocation=BOUNDARY_IN_PROCESS,
            executable=None,
            honesty_note=HONESTY_NOTE_STATUS,
        )
    getter = version_getter if version_getter is not None else _default_version
    try:
        version = getter(ENGINE_NAME)
    except Exception:
        version = None
    return EngineCapability(
        name=ENGINE_NAME,
        role="secondary",
        available=True,
        version=str(version) if version else "unknown",
        license=LICENSE_CADQUERY,
        license_boundary=LICENSE_BOUNDARY_CADQUERY,
        reasons=[],
        capabilities=dict(CADQUERY_CAPABILITIES),
        invocation=BOUNDARY_IN_PROCESS,
        executable=None,
        honesty_note=HONESTY_NOTE_STATUS,
    )


def validate_cadquery_script(script: str) -> bool:
    """静态校验 CadQuery 脚本：可 ``ast.parse``、仅白名单 import、无危险调用。"""
    if not isinstance(script, str) or not script.strip():
        raise EngineParamError("UNSAFE_CADQUERY_SCRIPT", "script is empty")
    try:
        tree = ast.parse(script)
    except SyntaxError as exc:
        raise EngineParamError("UNSAFE_CADQUERY_SCRIPT", f"script is not valid Python: {exc.msg}") from None
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in ALLOWED_IMPORT_MODULES:
                    raise EngineParamError(
                        "UNSAFE_CADQUERY_SCRIPT", f"forbidden import {alias.name!r} in generated script"
                    )
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root not in ALLOWED_IMPORT_MODULES:
                raise EngineParamError(
                    "UNSAFE_CADQUERY_SCRIPT", f"forbidden import-from {node.module!r} in generated script"
                )
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in FORBIDDEN_CALL_NAMES:
                raise EngineParamError("UNSAFE_CADQUERY_SCRIPT", f"forbidden call {func.id!r} in generated script")
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
                if func.value.id == "os" and func.attr in FORBIDDEN_OS_ATTRS:
                    raise EngineParamError(
                        "UNSAFE_CADQUERY_SCRIPT", f"forbidden call os.{func.attr} in generated script"
                    )
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr not in ("__name__",):
                raise EngineParamError("UNSAFE_CADQUERY_SCRIPT", f"forbidden dunder attribute {node.attr!r}")
    return True


def generate_cadquery_script(shape: str, params: Mapping[str, Any] | None = None) -> str:
    """生成并校验标准 CadQuery 参数化脚本（纯字符串、零子进程、确定性）。"""
    normalized = validate_shape_params(shape, params)
    import json as _json

    script = _CQ_TEMPLATE.replace("@@SHAPE@@", _json.dumps(shape)).replace(
        "@@PARAMS@@", _json.dumps(normalized, sort_keys=True)
    )
    validate_cadquery_script(script)
    return script


def _measure_step(step_path: str) -> dict[str, Any]:
    """用 build123d 回读 STEP（B-rep）测包围盒/体积/有效性。"""
    from build123d import import_step

    shape = import_step(step_path)
    solids = list(shape.solids())
    bb = shape.bounding_box()
    bbox = [
        float(bb.max.X) - float(bb.min.X),
        float(bb.max.Y) - float(bb.min.Y),
        float(bb.max.Z) - float(bb.min.Z),
    ]
    volume = float(sum(float(s.volume) for s in solids))
    valid = bool(solids) and all(bool(s.is_valid() if callable(s.is_valid) else s.is_valid) for s in solids)
    return {"solid_count": len(solids), "valid": valid, "bbox_size_mm": bbox, "volume_mm3": volume}


def execute_cadquery(
    shape: str,
    params: Mapping[str, Any] | None = None,
    *,
    timeout_s: float | None = DEFAULT_EXEC_TIMEOUT_S,
    capability: EngineCapability | None = None,
    runner: Callable[[list[str], str, dict[str, str], float], SubprocessOutcome] | None = None,
    python_executable: str | None = None,
    workdir_root: str | None = None,
) -> EngineExecutionResult:
    """执行 CadQuery 参数化脚本（仅本机已装时真执行；未装诚实 unavailable）。

    ``runner`` 仅用于测试注入（控制链路验证），默认走 :func:`run_isolated_subprocess`。
    """
    normalized = validate_shape_params(shape, params)
    script = generate_cadquery_script(shape, normalized)
    expected = expected_metrics(shape, normalized)
    script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
    try:
        timeout = validate_timeout(timeout_s)
    except ValueError as exc:
        raise EngineParamError("INVALID_TIMEOUT", str(exc)) from None

    cap = capability if capability is not None else probe_cadquery()
    result = EngineExecutionResult(
        engine=ENGINE_NAME,
        shape=shape,
        params=normalized,
        engine_version=cap.version,
        script_sha256=script_sha,
        script=script,
        expected=expected,
        timeout_s=timeout,
        honesty_note=HONESTY_NOTE_EXECUTE,
    )

    if not cap.available:
        result.status = "unavailable"
        result.error_code = "ENGINE_UNAVAILABLE"
        result.message = (
            "本机未安装 CadQuery（cadquery_not_installed）：只返回已校验的 CadQuery .py 脚本草案，"
            "未执行任何 CadQuery 代码，未产生 STEP 文件。"
        )
        result.reasons = list(cap.reasons) or [REASON_NOT_INSTALLED]
        result.honesty_note = (
            "未安装 CadQuery → 诚实 unavailable（executed=false）；脚本仅为已校验草案，需用户自行安装后运行。"
        )
        return result

    workdir = tempfile.mkdtemp(prefix="ais-cq-exec-", dir=workdir_root)
    result.workdir = workdir
    try:
        script_path = os.path.join(workdir, "script.py")
        with open(script_path, "w", encoding="utf-8") as fh:
            fh.write(script)
        cmd = [python_executable or sys.executable, "-I", "-B", "script.py"]
        result.command = list(cmd)
        env = minimal_subprocess_env(workdir)
        if runner is not None:
            outcome = runner(cmd, workdir, env, timeout)
        else:
            outcome = run_isolated_subprocess(cmd, workdir, env, timeout)
        result.invoked = bool(outcome.launched)
        result.duration_s = float(outcome.duration_s)
        result.returncode = outcome.returncode
        result.timed_out = bool(outcome.timed_out)
        result.process_group_killed = bool(outcome.process_group_killed)
        result.stdout_tail = outcome.stdout
        result.stderr_tail = outcome.stderr
        for line in outcome.stdout.splitlines():
            if line.startswith("AIS_CADQUERY_RESULT "):
                result.result_line = line

        if not outcome.launched:
            result.error_code = "ENGINE_LAUNCH_FAILED"
            result.message = f"CadQuery 执行进程无法启动：{outcome.launch_error or 'launch failed'}"
            result.reasons = ["launch_failed"]
            return result
        if outcome.timed_out:
            result.status = "failed"
            result.error_code = "ENGINE_EXEC_TIMEOUT"
            result.message = f"CadQuery 执行超时（{timeout}s），已强杀进程组。"
            result.reasons = ["timeout"]
            return result
        if outcome.returncode != 0:
            result.error_code = "ENGINE_EXEC_FAILED"
            result.message = f"CadQuery 执行失败，退出码 {outcome.returncode}。"
            result.reasons = [f"exit_code_{outcome.returncode}"]
            return result

        step_path = os.path.join(workdir, "part.step")
        if not os.path.isfile(step_path) or os.path.getsize(step_path) <= 0:
            result.error_code = "ENGINE_NO_OUTPUT"
            result.message = "CadQuery 进程正常退出但没有产出 part.step，诚实判失败。"
            result.reasons = ["missing_part_step"]
            return result
        with open(step_path, "rb") as fh:
            head = fh.read(64).lstrip(b"\xef\xbb\xbf \t\r\n")
        if not head.startswith(b"ISO-10303-21;"):
            result.error_code = "ENGINE_OUTPUT_INVALID"
            result.message = "产出的 part.step 不是合法 STEP 文件头（ISO-10303-21;），诚实判失败。"
            result.reasons = ["invalid_step_header"]
            return result
        try:
            measured = _measure_step(step_path)
        except Exception as exc:
            result.error_code = "ENGINE_OUTPUT_INVALID"
            result.message = f"part.step 回读失败：{type(exc).__name__}"
            result.reasons = ["step_reread_failed"]
            return result
        comparison = compare_geometry(
            expected,
            measured["bbox_size_mm"],
            measured["volume_mm3"],
            bbox_tol_mm=BBOX_TOL_CADQUERY_MM,
            volume_rel_tol=VOLUME_REL_TOL_CADQUERY,
        )
        result.measured = measured
        result.comparison = comparison
        step_bytes = os.path.getsize(step_path)
        with open(step_path, "rb") as fh:
            step_sha = hashlib.sha256(fh.read()).hexdigest()
        result.outputs = [
            {
                "name": "part.step",
                "kind": "step",
                "bytes": step_bytes,
                "sha256": step_sha,
                "header_ok": True,
            }
        ]
        if not measured.get("valid"):
            result.error_code = "ENGINE_OUTPUT_INVALID"
            result.message = "回读的 STEP 实体无效（is_valid=false）。"
            result.reasons = ["step_solid_invalid"]
            return result
        if not comparison["within_tolerance"]:
            result.error_code = "ENGINE_OUTPUT_MISMATCH"
            result.message = (
                "CadQuery 产出的 STEP 几何与解析期望不一致"
                f"（包围盒最大误差 {comparison['bbox_max_abs_error_mm']} mm，体积相对误差 {comparison['volume_rel_error']}）。"
            )
            result.reasons = ["geometry_mismatch"]
            return result
        result.ok = True
        result.status = "ok"
        result.executed = True
        result.message = "CadQuery 真执行完成：导出 part.step 并经 build123d 回读校验通过。"
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


__all__ = [
    "ALLOWED_IMPORT_MODULES",
    "CADQUERY_CAPABILITIES",
    "ENGINE_NAME",
    "REASON_NOT_INSTALLED",
    "execute_cadquery",
    "generate_cadquery_script",
    "probe_cadquery",
    "validate_cadquery_script",
]
