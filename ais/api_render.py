"""HTTP API for 选项 B 第四棒：动画 / 渲染 / Blender 导出框架（只读 / dry-run）。

Mounted by ``ais.server.create_app`` under ``/api/v2``（4 endpoints）：

  GET  /api/v2/render/status
       本机 Blender 运行时诚实探测（只读：``shutil.which`` + 常见系统路径 + ``--version``）。
       未安装 → ``blender.available=false, reasons=["blender_not_found"]``；
       ``execution_enabled`` 只有在「执行开关打开 **且** Blender 可用」时才可能为 true
       （默认/无 Blender 环境恒为 false），且始终 ``has_rendered_output=false``。

  POST /api/v2/render/plan
       生成 **dry-run 渲染计划**：场景清单 + 关键帧采样摘要 + ``bpy`` 脚本草案。
       请求体二选一提供场景来源：``{"scene": {...}}`` 或 ``{"preset": "studio"|"turntable",
       "source_file": "part.glb", ...}``；可选 ``animation``（``turntable`` / ``exploded_view`` /
       ``camera_orbit`` / ``none``）与 ``mode``（``preview`` / ``render``）。
       响应永远 ``dry_run=true, executed=false, has_rendered_output=false``；
       ``?download=1`` 直接返回 ``render_scene.py`` 文本附件。

  POST /api/v2/render/export-bundle
       流式返回**确定性** ``.zip`` Blender 工程包（``scene_manifest.json`` +
       ``render_scene.py`` + ``README_BLENDER.txt``，可选经 ``assets_b64`` 嵌入内存资产字节
       ``assets/<safe_basename>``）。资产名 fail-closed 校验（拒绝 ``..`` / 路径分隔符 /
       控制字符 / 非白名单后缀）；所有文本条目经泄露扫描（零本机绝对路径 / 零密钥形态）。
       响应头标明 ``X-AIS-Render-Executed: false``。

  POST /api/v2/render/execute
       **C5：真实无头 Blender 执行链路（fail-closed）**。
       * 执行开关未开启（``AIS_ENABLE_RENDER_EXECUTE=1`` 未设置，旧名
         ``AIS_RENDER_EXECUTION_ENABLED`` 仍兼容）→ ``403 RENDER_DISABLED``；
       * 开关开启但本机没有可用的 Blender（>= 4.2）→ ``503 BLENDER_UNAVAILABLE``；
       * 开关开启且探测到真实 Blender → 调用 :func:`ais.render.executor.execute_blender_render`
         真正启动 ``blender --background --python <script> -- ...`` 无头渲染
         （独立临时目录 + 最小环境变量 + ``timeout_s`` 超时强杀进程组 + 输出 PNG/MP4 魔数与尺寸回读校验）；
         只有全部校验通过才返回 ``200 {ok:true, executed:true, has_rendered_output:true, outputs:[...]}``；
         超时 / 非零退出 / 无输出 / 魔数尺寸不符一律诚实报错（``executed:false``），绝不假成功。

错误响应统一信封：``{"ok": false, "executed": false, "dry_run": true,
"error": {"code", "message", ...}}``（执行端点不带 ``dry_run=true``）。
现有 STEP/STL/SVG/BOM/GLB/templates/KB 端点零改动。
"""

from __future__ import annotations

import base64
import hashlib
import io
import os
import zipfile
from typing import Any

from fastapi import APIRouter, Body, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ais.render.animation import (
    AnimationTrack,
    camera_orbit_animation,
    exploded_view_animation,
    summarize_tracks,
    turntable_animation,
    validate_tracks,
)
from ais.render.blender_export import (
    MAX_EMBED_FILE_BYTES,
    export_blender_bundle_bytes,
    generate_blender_script,
)
from ais.render.errors import RenderError
from ais.render.executor import (
    LEGACY_RENDER_EXECUTE_ENV,
    RENDER_EXECUTE_ENV,
    BlenderExecutionResult,
    execute_blender_render,
)
from ais.render.probe import BlenderRuntimeStatus, HONESTY_NOTE as PROBE_HONESTY_NOTE, probe_blender
from ais.render.scene import (
    RenderScene,
    make_studio_scene,
    make_turntable_scene,
    scene_from_dict,
    validate_asset_filename,
    validation_issues,
)

MODULE_NAME = "render_blender"
RENDER_EXECUTION_ENV = RENDER_EXECUTE_ENV
RENDER_EXECUTION_ENV_LEGACY = LEGACY_RENDER_EXECUTE_ENV
DRY_RUN_NOTE = (
    "只生成 dry-run 渲染计划与 Blender 脚本草案：未执行 Blender，未产生任何渲染图像或视频。"
)
EXECUTE_NOTE = (
    "真实渲染执行默认关闭（fail-closed）：需 AIS_ENABLE_RENDER_EXECUTE=1 且本机安装真实 Blender（>= 4.2）；"
    "失败/超时/输出校验不通过一律诚实报错（executed=false），绝不伪造渲染结果。"
)
HONESTY_NOTE = (
    "本 API 做场景契约校验、纯数学动画采样、Blender 脚本/工程包 dry-run 导出、只读运行时探测与"
    "（开关打开 + 本机有真实 Blender 时的）无头真执行；没有 Blender 时探测诚实返回 available=false，"
    "真实渲染执行接口默认 403 / 无 Blender 时 503，绝不假渲染。"
)

MAX_BASE64_CHARS = (MAX_EMBED_FILE_BYTES * 4) // 3 + 64

_STATUS_BY_CODE: dict[str, int] = {
    "MISSING_SCENE": 422,
    "INVALID_REQUEST": 422,
    "INVALID_SCENE": 422,
    "INVALID_PRESET": 422,
    "INVALID_PARAMETER": 422,
    "INVALID_ANIMATION": 422,
    "INVALID_MODE": 422,
    "UNKNOWN_ANIMATION_TARGET": 422,
    "DUPLICATE_TRACK_TARGET": 422,
    "INVALID_ASSET_NAME": 400,
    "UNSAFE_ASSET_NAME": 400,
    "UNSUPPORTED_ASSET_FORMAT": 422,
    "DUPLICATE_ASSET_FILE": 422,
    "INVALID_ASSET_BYTES": 422,
    "TOO_MANY_ASSETS": 422,
    "UNSAFE_BUNDLE_CONTENT": 400,
    "ASSET_TOO_LARGE": 413,
    "BUNDLE_TOO_LARGE": 413,
    "RENDER_DISABLED": 403,
    "BLENDER_UNAVAILABLE": 503,
    "INVALID_TIMEOUT": 422,
    "MISSING_REQUEST": 422,
    "BLENDER_LAUNCH_FAILED": 502,
    "RENDER_TIMEOUT": 504,
    "RENDER_FAILED": 502,
    "RENDER_NO_OUTPUT": 502,
    "RENDER_OUTPUT_INVALID": 502,
    "RENDER_EXECUTION_NOT_IMPLEMENTED": 501,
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
        content={"ok": False, "executed": False, "dry_run": True, "error": err},
    )


def _execute_error(status_code: int, code: str, message: str, **extra: Any) -> JSONResponse:
    err: dict[str, Any] = {"code": code, "message": message}
    if extra:
        err.update(extra)
    return JSONResponse(
        status_code=status_code,
        content={
            "ok": False,
            "executed": False,
            "has_rendered_output": False,
            "error": err,
        },
    )


def _render_error_response(exc: RenderError) -> JSONResponse:
    status_code = _STATUS_BY_CODE.get(exc.code, 422)
    return _error(status_code, exc.code, exc.message, **exc.details)


# --------------------------------------------------------------------------- #
# 探测与执行开关
# --------------------------------------------------------------------------- #
def _probe(request: Request) -> BlenderRuntimeStatus:
    injected = getattr(request.app.state, "render_probe", None)
    if callable(injected):
        return injected()
    return probe_blender()


def _switch_enabled(request: Request) -> bool:
    if bool(getattr(request.app.state, "render_execution_enabled", False)):
        return True
    for env_name in (RENDER_EXECUTION_ENV, RENDER_EXECUTION_ENV_LEGACY):
        if os.environ.get(env_name, "").strip().lower() in ("1", "true", "yes", "on"):
            return True
    return False


# --------------------------------------------------------------------------- #
# 请求模型
# --------------------------------------------------------------------------- #
class RenderPlanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scene: dict[str, Any] | None = None
    preset: str | None = Field(default=None, max_length=32)
    source_file: str | None = Field(default=None, max_length=128)
    asset_id: str = Field(default="part_main", max_length=64)
    material: str | None = Field(default=None, max_length=80)
    frames: int | None = None
    fps: int | None = None
    resolution_x: int | None = None
    resolution_y: int | None = None
    samples: int | None = None
    output_format: str | None = Field(default=None, max_length=16)
    mode: str = Field(default="preview", max_length=16)
    animation: dict[str, Any] | None = None


class RenderBundleIn(RenderPlanIn):
    mode: str = Field(default="render", max_length=16)
    assets_b64: dict[str, str] | None = None


class RenderExecuteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scene: dict[str, Any] | None = None
    preset: str | None = Field(default=None, max_length=32)
    source_file: str | None = Field(default=None, max_length=128)
    asset_id: str = Field(default="part_main", max_length=64)
    material: str | None = Field(default=None, max_length=80)
    frames: int | None = None
    mode: str = Field(default="preview", max_length=16)
    animation: dict[str, Any] | None = None
    assets_b64: dict[str, str] | None = None
    timeout_s: float | None = None


# --------------------------------------------------------------------------- #
# 场景 / 动画构建
# --------------------------------------------------------------------------- #
def _preset_kwargs(payload: RenderPlanIn) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"asset_id": payload.asset_id}
    if payload.material is not None:
        kwargs["material"] = payload.material
    for field in ("fps", "resolution_x", "resolution_y", "samples"):
        val = getattr(payload, field, None)
        if val is not None:
            kwargs[field] = val
    output_format = getattr(payload, "output_format", None)
    if output_format is not None:
        kwargs["output_format"] = output_format
    return kwargs


def _build_scene(payload: RenderPlanIn) -> RenderScene:
    if payload.scene is not None:
        if payload.preset is not None:
            raise RenderError("INVALID_REQUEST", "scene 与 preset 只能提供其一")
        return scene_from_dict(payload.scene)
    if payload.preset is None:
        raise RenderError("MISSING_SCENE", "请提供 scene 对象或 preset（studio / turntable）")
    preset = payload.preset.strip().lower()
    kwargs = _preset_kwargs(payload)
    try:
        if preset == "studio":
            return make_studio_scene(payload.source_file, **kwargs)
        if preset == "turntable":
            if payload.frames is not None:
                kwargs["frames"] = payload.frames
            return make_turntable_scene(payload.source_file, **kwargs)
    except ValidationError as exc:
        raise RenderError(
            "INVALID_SCENE", "preset 场景参数校验失败（详见 issues）", issues=validation_issues(exc)
        ) from None
    raise RenderError("INVALID_PRESET", f"unknown preset {preset!r}; allowed: ['studio', 'turntable']")


def _build_tracks(scene: RenderScene, anim: dict[str, Any] | None) -> list[AnimationTrack]:
    if anim is None:
        return []
    if not isinstance(anim, dict):
        raise RenderError("INVALID_ANIMATION", "animation 必须是 JSON 对象")
    kind = anim.get("type")
    if kind in (None, "none"):
        return []
    try:
        if kind == "turntable":
            target_kind = anim.get("target", anim.get("kind", "asset"))
            if target_kind not in ("asset", "camera"):
                raise RenderError("INVALID_ANIMATION", "animation.target must be 'asset' or 'camera'")
            if target_kind == "asset" and scene.assets:
                default_target = scene.assets[0].asset_id
            else:
                default_target = scene.camera.id
            target_id = anim.get("target_id", default_target)
            frames = anim.get("frames", scene.frame_count)
            base = scene.asset_by_id(target_id) if target_kind == "asset" else None
            pose_kwargs: dict[str, Any] = {}
            if base is not None:
                pose_kwargs = {
                    "position": base.position,
                    "rotation_deg": base.rotation_deg,
                    "scale": base.scale,
                }
            else:
                for field in ("position", "rotation_deg", "scale"):
                    if field in anim:
                        pose_kwargs[field] = anim[field]
            track = turntable_animation(
                target_id,
                frames,
                anim.get("turns", 1.0),
                kind=target_kind,
                start_frame=anim.get("start_frame", scene.render.frame_start),
                ease=anim.get("ease", "linear"),
                **pose_kwargs,
            )
            return [track]
        if kind == "exploded_view":
            parts = anim.get("parts")
            if not isinstance(parts, list) or not parts:
                raise RenderError("INVALID_ANIMATION", "exploded_view 需要非空 parts 列表")
            return exploded_view_animation(
                parts,
                anim.get("start_frame", scene.render.frame_start),
                anim.get("end_frame", scene.render.frame_end),
                distance=anim.get("distance", 1.0),
                ease=anim.get("ease", "ease_in_out"),
                close_back=bool(anim.get("close_back", False)),
                scene=scene,
            )
        if kind == "camera_orbit":
            if "target" not in anim or "radius" not in anim or "elevation_deg" not in anim:
                raise RenderError(
                    "INVALID_ANIMATION",
                    "camera_orbit 需要 target ([x,y,z])、radius 与 elevation_deg",
                )
            track = camera_orbit_animation(
                anim["target"],
                anim["radius"],
                anim["elevation_deg"],
                anim.get("frames", scene.frame_count),
                camera_id=anim.get("camera_id", scene.camera.id),
                start_frame=anim.get("start_frame", scene.render.frame_start),
                turns=anim.get("turns", 1.0),
                start_azimuth_deg=anim.get("start_azimuth_deg", 0.0),
            )
            return [track]
        raise RenderError(
            "INVALID_ANIMATION",
            f"unknown animation type {kind!r}; allowed: turntable / exploded_view / camera_orbit / none",
        )
    except ValidationError as exc:
        raise RenderError(
            "INVALID_ANIMATION", "animation 参数校验失败（详见 issues）", issues=validation_issues(exc)
        ) from None


def _build_scene_and_tracks(payload: RenderPlanIn) -> tuple[RenderScene, list[AnimationTrack]]:
    scene = _build_scene(payload)
    tracks = _build_tracks(scene, payload.animation)
    validate_tracks(tracks, scene)
    return scene, tracks


def _decode_assets_b64(assets_b64: dict[str, str] | None) -> dict[str, bytes] | None:
    if assets_b64 is None:
        return None
    if not isinstance(assets_b64, dict):
        raise RenderError("INVALID_ASSET_BYTES", "assets_b64 必须是 {filename: base64} 映射")
    out: dict[str, bytes] = {}
    for name, b64 in assets_b64.items():
        # 先做 fail-closed 文件名检查（路径穿越 / 非法后缀在解码前就拒绝）
        validate_asset_filename(name)
        if not isinstance(b64, str) or not b64:
            raise RenderError("INVALID_ASSET_BYTES", f"asset {name!r} must be a non-empty base64 string")
        if len(b64) > MAX_BASE64_CHARS:
            raise RenderError("ASSET_TOO_LARGE", f"asset {name!r} exceeds the embedded size limit")
        try:
            raw = base64.b64decode(b64.encode("ascii"), validate=True)
        except Exception:
            raise RenderError("INVALID_ASSET_BYTES", f"asset {name!r} is not valid base64") from None
        if len(raw) > MAX_EMBED_FILE_BYTES:
            raise RenderError("ASSET_TOO_LARGE", f"asset {name!r} exceeds the embedded size limit")
        out[name] = raw
    return out


# --------------------------------------------------------------------------- #
# Router
# --------------------------------------------------------------------------- #
def build_render_router() -> APIRouter:
    api = APIRouter(prefix="/api/v2", tags=["render-blender"])

    @api.get("/render/status")
    def render_status_endpoint(request: Request) -> JSONResponse:
        status = _probe(request)
        switch = _switch_enabled(request)
        execution_enabled = bool(switch and status.available)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "module": MODULE_NAME,
                "blender": status.to_dict(),
                "execution_enabled": execution_enabled,
                "execution_switch_enabled": switch,
                "execution_switch_env": RENDER_EXECUTION_ENV,
                "execution_switch_env_legacy": RENDER_EXECUTION_ENV_LEGACY,
                "real_execution_supported": True,
                "has_rendered_output": False,
                "honesty_note": HONESTY_NOTE,
            },
        )

    @api.post("/render/plan")
    def render_plan_endpoint(payload: RenderPlanIn, request: Request, download: bool = False) -> Response:
        try:
            scene, tracks = _build_scene_and_tracks(payload)
            script = generate_blender_script(scene, tracks, mode=payload.mode)
        except RenderError as exc:
            return _render_error_response(exc)
        if download:
            return PlainTextResponse(
                script,
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": 'attachment; filename="render_scene.py"',
                    "X-Content-Type-Options": "nosniff",
                    "Cache-Control": "no-store",
                    "X-AIS-Render-Dry-Run": "true",
                    "X-AIS-Render-Executed": "false",
                },
            )
        status = _probe(request)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "module": MODULE_NAME,
                "dry_run": True,
                "executed": False,
                "has_rendered_output": False,
                "mode": payload.mode,
                "scene": scene.model_dump(mode="json"),
                "animation_tracks": [t.model_dump(mode="json") for t in tracks],
                "sampling_summary": summarize_tracks(tracks, max_samples=5),
                "script": script,
                "script_sha256": hashlib.sha256(script.encode("utf-8")).hexdigest(),
                "blender": status.to_dict(),
                "honesty_note": DRY_RUN_NOTE,
            },
        )

    @api.post("/render/export-bundle")
    def render_export_bundle_endpoint(payload: RenderBundleIn, request: Request) -> Response:
        try:
            scene, tracks = _build_scene_and_tracks(payload)
            assets = _decode_assets_b64(payload.assets_b64)
            zip_bytes = export_blender_bundle_bytes(scene, tracks, asset_files=assets, mode=payload.mode)
        except RenderError as exc:
            return _render_error_response(exc)
        try:
            entries = zipfile.ZipFile(io.BytesIO(zip_bytes)).namelist()
        except Exception:  # pragma: no cover - 防御
            entries = []
        fname = f"ais_render_bundle_{scene.scene_id}.zip"
        headers = {
            "Content-Disposition": f'attachment; filename="{fname}"',
            "Content-Length": str(len(zip_bytes)),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
            "X-AIS-Render-Dry-Run": "true",
            "X-AIS-Render-Executed": "false",
            "X-AIS-Render-Has-Output": "false",
            "X-AIS-Render-Mode": payload.mode,
            "X-AIS-Render-Bundle-Bytes": str(len(zip_bytes)),
            "X-AIS-Render-Bundle-Sha256": hashlib.sha256(zip_bytes).hexdigest(),
            "X-AIS-Render-Bundle-Entries": ",".join(entries),
        }
        return Response(content=zip_bytes, media_type="application/zip", headers=headers)

    @api.post("/render/execute")
    def render_execute_endpoint(
        request: Request,
        payload: RenderExecuteIn | None = Body(default=None),
    ) -> JSONResponse:
        status = _probe(request)
        enabled = _switch_enabled(request)
        if not enabled:
            return _execute_error(
                403,
                "RENDER_DISABLED",
                "渲染执行默认关闭（execution_enabled=false）：本接口不会运行 Blender，也不会伪造渲染结果；"
                "请使用 POST /api/v2/render/plan 或 /api/v2/render/export-bundle 获取 dry-run 脚本/工程包。",
                reasons=["render_execution_disabled"],
                execution_switch_env=RENDER_EXECUTION_ENV,
                blender=status.to_dict(),
                honesty_note="未执行任何渲染（零假成功）。",
            )
        if not status.available:
            return _execute_error(
                503,
                "BLENDER_UNAVAILABLE",
                "本机没有可用的 Blender 运行时；不会假装已经渲染出 PNG/EXR/MP4。",
                reasons=list(status.reasons) or ["blender_unavailable"],
                blender=status.to_dict(),
                honesty_note="未执行任何渲染（fail-closed）。",
            )
        if payload is None:
            return _execute_error(
                422,
                "MISSING_REQUEST",
                "缺少请求体：请提供 scene 或 preset（studio / turntable）等渲染参数。",
                reasons=["missing_request_body"],
                blender=status.to_dict(),
                honesty_note="未执行任何渲染。",
            )
        try:
            scene, tracks = _build_scene_and_tracks(payload)
            assets = _decode_assets_b64(payload.assets_b64)
        except RenderError as exc:
            return _execute_error(
                _STATUS_BY_CODE.get(exc.code, 422),
                exc.code,
                exc.message,
                reasons=[exc.code.lower()],
                **exc.details,
                blender=status.to_dict(),
                honesty_note="未执行任何渲染（参数校验失败）。",
            )
        executor = getattr(request.app.state, "render_executor", None)
        timeout_s = payload.timeout_s
        if timeout_s is None:
            timeout_s = getattr(request.app.state, "render_timeout_s", None)
        try:
            if callable(executor):
                result = executor(scene, tracks, mode=payload.mode, status=status, timeout_s=timeout_s, assets=assets)
            else:
                result = execute_blender_render(
                    scene,
                    tracks,
                    mode=payload.mode,
                    status=status,
                    timeout_s=timeout_s,
                    asset_files=assets,
                )
        except RenderError as exc:
            return _execute_error(
                _STATUS_BY_CODE.get(exc.code, 422),
                exc.code,
                exc.message,
                reasons=[exc.code.lower()],
                **exc.details,
                blender=status.to_dict(),
                honesty_note="未执行任何渲染（参数校验失败）。",
            )
        if not isinstance(result, BlenderExecutionResult):
            return _execute_error(
                500,
                "RENDER_EXECUTOR_CONTRACT_ERROR",
                "注入的执行器未返回 BlenderExecutionResult，诚实判失败。",
                reasons=["invalid_executor_result"],
                blender=status.to_dict(),
                honesty_note="未接受任何渲染结果。",
            )
        if not result.ok:
            status_code = _STATUS_BY_CODE.get(result.error_code or "", 502)
            body = result.to_dict()
            return JSONResponse(
                status_code=status_code,
                content={
                    "ok": False,
                    "executed": False,
                    "has_rendered_output": False,
                    "error": {
                        "code": result.error_code or "RENDER_FAILED",
                        "message": result.message,
                        "reasons": list(result.reasons),
                        "detail": body,
                        "blender": status.to_dict(),
                        "honesty_note": result.honesty_note,
                    },
                },
            )
        body = result.to_dict()
        png_b64 = result.inline_base64()
        body["ok"] = True
        body["executed"] = True
        body["has_rendered_output"] = True
        body["dry_run"] = False
        body["module"] = MODULE_NAME
        body["blender"] = status.to_dict()
        body["outputs_base64"] = png_b64
        body["outputs_base64_included"] = bool(png_b64)
        return JSONResponse(status_code=200, content=body)

    return api


__all__ = [
    "DRY_RUN_NOTE",
    "EXECUTE_NOTE",
    "HONESTY_NOTE",
    "MODULE_NAME",
    "PROBE_HONESTY_NOTE",
    "RENDER_EXECUTION_ENV",
    "RENDER_EXECUTION_ENV_LEGACY",
    "RenderBundleIn",
    "RenderExecuteIn",
    "RenderPlanIn",
    "build_render_router",
]
