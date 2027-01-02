"""HTTP API for C5：多引擎能力契约（build123d / CadQuery / OpenSCAD）+ 隔离执行。

Mounted by ``ais.server.create_app`` under ``/api/v2``（3 endpoints）：

  GET  /api/v2/engines/status
       如实报告本机三个引擎的 ``available`` / ``version`` / ``license`` /
       ``license_boundary`` / ``reasons[]`` / ``capabilities`` / ``invocation``。
       * ``build123d`` — 主引擎（Apache-2.0，进程内 Python 库）；
       * ``cadquery``  — 可选次引擎（未装 → ``available=false, reasons=["cadquery_not_installed"]``）；
       * ``openscad``  — **GPL-2.0**，仅外部 CLI 子进程隔离调用
         （未装 → ``available=false, reasons=["openscad_not_found"]``；
         ``license_boundary`` 明确写「绝不 import / 绝不静态动态链接进主进程 / 不进 pyproject.toml」）。

  POST /api/v2/engines/script
       生成并静态校验参数化脚本文本（``{"engine": "openscad"|"cadquery", "shape": "box"|"cylinder"|
       "mounting_plate", "params": {...}}``）。**零子进程、未执行任何引擎**：
       ``dry_run=true, executed=false, subprocess_invoked=false``；``?download=1`` 返回文本附件。
       参数严格白名单 + 数值校验（任何字符串/注入/NaN/inf/越界/未知参数 → 422 ``INVALID_PARAMS``）。

  POST /api/v2/engines/execute
       默认 **fail-closed**：``AIS_ENABLE_MULTI_ENGINE_EXECUTE=1`` 未开启 → ``403 ENGINE_EXECUTION_DISABLED``；
       开启后仍要求对应引擎真可用：未装 → ``503 ENGINE_UNAVAILABLE``（带 ``reasons`` / ``capability``）；
       真可用时才走隔离进程执行（CadQuery：``python -I -B`` 导 STEP + build123d 回读对比；
       OpenSCAD：``openscad -o out.stl model.scad`` 外部 CLI + trimesh 回读闭合性/包围盒/体积）；
       超时 / 非零退出 / 无输出 / 几何不符一律 ``executed=false`` 诚实报错（绝不假成功）。

错误信封：``{"ok": false, "executed": false, "error": {"code", "message", ...}}``。
"""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Body, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field

from ais.engines.contract import (
    DEFAULT_EXEC_TIMEOUT_S,
    ENGINE_NAMES,
    EXECUTABLE_ENGINE_NAMES,
    EXECUTION_ENV,
    HONESTY_NOTE_EXECUTE,
    HONESTY_NOTE_SCRIPT,
    HONESTY_NOTE_STATUS,
    LICENSE_BOUNDARY_OPENSCAD,
    EngineCapability,
    EngineExecutionResult,
)
from ais.engines.parametric_shapes import (
    SHAPES,
    SHAPE_DESCRIPTIONS,
    EngineParamError,
    validate_shape_params,
)
from ais.engines.registry import (
    MODULE_NAME,
    execute_engine,
    generate_engine_script,
    probe_all_engines,
    probe_engine,
)

EXECUTION_SWITCH_ENV = EXECUTION_ENV

HONESTY_NOTE_API = (
    "本 API 只读探测本机引擎、生成并静态校验参数化脚本文本，以及在开关打开且引擎真可用时"
    "启动隔离进程执行；未安装的引擎诚实 unavailable，失败一律 executed=false，绝不假装已运行。"
)

_STATUS_BY_CODE: dict[str, int] = {
    "INVALID_ENGINE": 422,
    "INVALID_SHAPE": 422,
    "INVALID_PARAMS": 422,
    "INVALID_TIMEOUT": 422,
    "ENGINE_SCRIPT_NOT_SUPPORTED": 422,
    "EXECUTE_ENGINE_NOT_SUPPORTED": 422,
    "MISSING_REQUEST": 422,
    "UNSAFE_CADQUERY_SCRIPT": 422,
    "UNSAFE_SCAD_SCRIPT": 422,
    "ENGINE_EXECUTION_DISABLED": 403,
    "ENGINE_UNAVAILABLE": 503,
    "ENGINE_LAUNCH_FAILED": 502,
    "ENGINE_EXEC_TIMEOUT": 504,
    "ENGINE_EXEC_FAILED": 502,
    "ENGINE_NO_OUTPUT": 502,
    "ENGINE_OUTPUT_INVALID": 502,
    "ENGINE_OUTPUT_MISMATCH": 502,
}


# --------------------------------------------------------------------------- #
# 响应辅助
# --------------------------------------------------------------------------- #
def _error(status_code: int, code: str, message: str, **extra: Any) -> JSONResponse:
    err: dict[str, Any] = {"code": code, "message": message}
    if extra:
        err.update(extra)
    return JSONResponse(
        status_code=status_code,
        content={"ok": False, "executed": False, "error": err},
    )


def _param_error_response(exc: EngineParamError, **extra: Any) -> JSONResponse:
    code = _STATUS_BY_CODE.get(exc.code, 422)
    body: dict[str, Any] = {"code": exc.code, "message": exc.message}
    if exc.issues:
        body["issues"] = exc.issues
    body.update(extra)
    return JSONResponse(status_code=code, content={"ok": False, "executed": False, "error": body})


# --------------------------------------------------------------------------- #
# 请求模型
# --------------------------------------------------------------------------- #
class EngineScriptIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    engine: str = Field(default="", max_length=32)
    shape: str = Field(default="", max_length=32)
    params: dict[str, Any] | None = None


class EngineExecuteIn(EngineScriptIn):
    timeout_s: float | None = None


# --------------------------------------------------------------------------- #
# 注入点 / 开关
# --------------------------------------------------------------------------- #
def _probe_all(request: Request) -> list[EngineCapability]:
    provider = getattr(request.app.state, "engine_status_provider", None)
    if callable(provider):
        caps = provider()
        if isinstance(caps, dict):
            ordered: list[EngineCapability] = []
            for name in ENGINE_NAMES:
                if name in caps:
                    ordered.append(caps[name])
            return ordered
        return list(caps)
    return probe_all_engines()


def _probe_one(request: Request, engine: str) -> EngineCapability:
    key = engine.strip().lower()
    for cap in _probe_all(request):
        if cap.name == key:
            return cap
    return probe_engine(key)


def _switch_enabled(request: Request) -> bool:
    if bool(getattr(request.app.state, "multi_engine_execution_enabled", False)):
        return True
    return os.environ.get(EXECUTION_SWITCH_ENV, "").strip().lower() in ("1", "true", "yes", "on")


# --------------------------------------------------------------------------- #
# Router
# --------------------------------------------------------------------------- #
def build_engines_router() -> APIRouter:
    api = APIRouter(prefix="/api/v2", tags=["engines"])

    @api.get("/engines/status")
    def engines_status_endpoint(request: Request) -> JSONResponse:
        caps = _probe_all(request)
        switch = _switch_enabled(request)
        engines = {c.name: c.to_dict() for c in caps}
        any_available = any(c.available for c in caps if c.name in EXECUTABLE_ENGINE_NAMES)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "module": MODULE_NAME,
                "engine_order": [c.name for c in caps],
                "count": len(caps),
                "engines": engines,
                "executable_engines": list(EXECUTABLE_ENGINE_NAMES),
                "shapes": list(SHAPES),
                "shape_descriptions": dict(SHAPE_DESCRIPTIONS),
                "execution_switch_enabled": switch,
                "execution_switch_env": EXECUTION_SWITCH_ENV,
                "execution_enabled": bool(switch and any_available),
                "has_executed_output": False,
                "license_policy": {
                    "openscad": {
                        "license": "GPL-2.0",
                        "boundary": LICENSE_BOUNDARY_OPENSCAD,
                        "allowed_usage": "isolated_external_cli_subprocess_only",
                        "in_pyproject": False,
                        "imported_in_process": False,
                    },
                    "note": "GPL/AGPL 强著佐权工具一律不进主依赖、不进主进程；OpenSCAD 仅作外部 CLI 子进程隔离调用。",
                },
                "honesty_note": HONESTY_NOTE_API,
            },
        )

    @api.post("/engines/script")
    def engines_script_endpoint(payload: EngineScriptIn, download: bool = False) -> Response:
        try:
            gen = generate_engine_script(payload.engine, payload.shape, payload.params)
        except EngineParamError as exc:
            return _param_error_response(exc, subprocess_invoked=False)
        if download:
            return PlainTextResponse(
                gen["script"],
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="{gen["filename"]}"',
                    "X-Content-Type-Options": "nosniff",
                    "Cache-Control": "no-store",
                    "X-AIS-Engine": gen["engine"],
                    "X-AIS-Engine-Executed": "false",
                    "X-AIS-Engine-Subprocess": "false",
                    "X-AIS-Engine-Script-Sha256": gen["script_sha256"],
                },
            )
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "module": MODULE_NAME,
                "dry_run": True,
                "executed": False,
                "subprocess_invoked": False,
                "engine": gen["engine"],
                "shape": gen["shape"],
                "params": gen["params"],
                "expected": gen["expected"],
                "language": gen["language"],
                "filename": gen["filename"],
                "validator": gen["validator"],
                "validation": {"syntax_ok": True, "safety_check": gen["validator"]},
                "script": gen["script"],
                "script_sha256": gen["script_sha256"],
                "honesty_note": HONESTY_NOTE_SCRIPT,
            },
        )

    @api.post("/engines/execute")
    def engines_execute_endpoint(
        request: Request,
        payload: EngineExecuteIn | None = Body(default=None),
    ) -> JSONResponse:
        if not _switch_enabled(request):
            return _error(
                403,
                "ENGINE_EXECUTION_DISABLED",
                "多引擎执行默认关闭（fail-closed）：未开启 AIS_ENABLE_MULTI_ENGINE_EXECUTE=1 时不会启动任何引擎进程，"
                "也不会伪造 STEP/STL 输出；可先用 POST /api/v2/engines/script 生成已校验脚本文本。",
                reasons=["engine_execution_disabled"],
                execution_switch_env=EXECUTION_SWITCH_ENV,
                honesty_note="未执行任何引擎（零假成功）。",
            )
        if payload is None:
            return _error(
                422,
                "MISSING_REQUEST",
                "缺少请求体：请提供 engine / shape / params。",
                reasons=["missing_request_body"],
                honesty_note="未执行任何引擎。",
            )
        engine_key = payload.engine.strip().lower() if isinstance(payload.engine, str) else ""
        if engine_key not in ENGINE_NAMES:
            return _error(
                422,
                "INVALID_ENGINE",
                f"unknown engine {payload.engine!r}; allowed: {list(ENGINE_NAMES)}",
                issues=[{"field": "engine", "code": "unknown_engine", "message": f"allowed: {list(ENGINE_NAMES)}"}],
                honesty_note="未执行任何引擎。",
            )
        if engine_key not in EXECUTABLE_ENGINE_NAMES:
            return _error(
                422,
                "EXECUTE_ENGINE_NOT_SUPPORTED",
                "build123d 是主引擎，已由主建模管线/沙箱执行；本执行接口只处理 cadquery 与 openscad。",
                issues=[
                    {"field": "engine", "code": "not_supported", "message": f"allowed: {list(EXECUTABLE_ENGINE_NAMES)}"}
                ],
                honesty_note="未执行任何引擎。",
            )
        try:
            normalized = validate_shape_params(payload.shape, payload.params)
            cap = _probe_one(request, engine_key)
        except EngineParamError as exc:
            return _param_error_response(exc, honesty_note="未执行任何引擎（参数/引擎校验失败）。")
        if not cap.available:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "executed": False,
                    "invoked": False,
                    "error": {
                        "code": "ENGINE_UNAVAILABLE",
                        "message": f"本机没有可用的 {engine_key} 引擎；不会假装已经执行或产出文件。",
                        "reasons": list(cap.reasons) or [f"{engine_key}_unavailable"],
                        "capability": cap.to_dict(),
                        "honesty_note": "未执行任何引擎（fail-closed）。",
                    },
                },
            )
        executor = getattr(request.app.state, "engine_executor", None)
        try:
            if callable(executor):
                result = executor(engine_key, payload.shape, normalized, payload.timeout_s, cap)
            else:
                result = execute_engine(
                    engine_key,
                    payload.shape,
                    normalized,
                    timeout_s=payload.timeout_s if payload.timeout_s is not None else DEFAULT_EXEC_TIMEOUT_S,
                    capability=cap,
                )
        except EngineParamError as exc:
            return _param_error_response(exc, capability=cap.to_dict())
        if not isinstance(result, EngineExecutionResult):
            return _error(
                500,
                "ENGINE_EXECUTOR_CONTRACT_ERROR",
                "注入的执行器未返回 EngineExecutionResult，诚实判失败。",
                reasons=["invalid_executor_result"],
                honesty_note="未接受任何执行结果。",
            )
        if not result.ok:
            status_code = _STATUS_BY_CODE.get(result.error_code or "", 502)
            return JSONResponse(
                status_code=status_code,
                content={
                    "ok": False,
                    "executed": False,
                    "invoked": bool(result.invoked),
                    "error": {
                        "code": result.error_code or "ENGINE_EXEC_FAILED",
                        "message": result.message,
                        "reasons": list(result.reasons),
                        "detail": result.to_dict(include_script=True),
                        "capability": cap.to_dict(),
                        "honesty_note": result.honesty_note,
                    },
                },
            )
        body = result.to_dict(include_script=True)
        body["ok"] = True
        body["executed"] = True
        body["dry_run"] = False
        body["module"] = MODULE_NAME
        body["capability"] = cap.to_dict()
        body["has_output"] = bool(result.outputs)
        return JSONResponse(status_code=200, content=body)

    return api


__all__ = [
    "EXECUTION_SWITCH_ENV",
    "HONESTY_NOTE_API",
    "EngineExecuteIn",
    "EngineScriptIn",
    "build_engines_router",
]
