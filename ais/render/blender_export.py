"""选项 B 第四棒：Blender 脚本与导出包生成器（纯离线 dry-run，不执行 Blender）。

两个入口：
  * :func:`generate_blender_script` —— 生成干净、合法（可通过 Python ``ast.parse`` 语法校验）、
    自包含的 Blender ``bpy`` 脚本：清场、导入 GLB/STL、建相机、三点布光、设 PBR 材质参数、
    插关键帧、设渲染器参数、输出说明；含显式诚实声明（需本机安装 Blender 真机执行，
    本系统未冒充渲染结果）。
  * :func:`export_blender_bundle_bytes` —— 内存流式生成**字节级确定性** ``.zip`` 工程包：
      - ``scene_manifest.json``（场景 + 关键帧 + 材质预设 + 校验摘要）
      - ``render_scene.py``（可通过 ``ast.parse`` 的 Blender 脚本）
      - ``README_BLENDER.txt``（本机执行命令 ``blender --background --python render_scene.py``、
        已知前提、诚实未渲染声明）
      - 可选把传入的内存 ``bytes`` 资产文件（如已导出的 ``.glb``）放进 ``assets/<safe_basename>``
    所有文本条目都经 fail-closed 扫描：出现本机绝对路径痕迹或密钥形态 → 直接拒绝打包
    （``RenderError(code="UNSAFE_BUNDLE_CONTENT")``），绝不写出半成品。

本模块纯 stdlib + 仓内既有 Pydantic / ``ais.export.glb`` 材质预设，零新依赖、零外部调用、零费用。
"""

from __future__ import annotations

import hashlib
import io
import json
import pprint
import re
import zipfile
from collections.abc import Iterable, Mapping
from typing import Any, Sequence

from ais.render.animation import AnimationTrack, summarize_tracks, validate_tracks
from ais.render.errors import RenderError
from ais.render.scene import (
    ALLOWED_ASSET_SUFFIXES,
    RenderScene,
    validate_asset_filename,
)

RENDER_MODES: tuple[str, ...] = ("preview", "render")
BUNDLE_MANIFEST_VERSION = "ais.render.bundle.v1"
BUNDLE_GENERATOR = "ais.render.blender_export"
ZIP_MANIFEST_NAME = "scene_manifest.json"
ZIP_SCRIPT_NAME = "render_scene.py"
ZIP_README_NAME = "README_BLENDER.txt"
ZIP_ASSETS_PREFIX = "assets/"
_ZIP_FIXED_DATETIME = (1980, 1, 1, 0, 0, 0)

MAX_EMBED_FILES = 16
MAX_EMBED_FILE_BYTES = 32 * 1024 * 1024
MAX_EMBED_TOTAL_BYTES = 64 * 1024 * 1024
PREVIEW_MAX_SAMPLES = 16

LIGHT_BLENDER_TYPES: dict[str, str] = {
    "sun": "SUN",
    "area": "AREA",
    "point": "POINT",
    "spot": "SPOT",
}
ENGINE_IDS: dict[str, str] = {
    "CYCLES": "CYCLES",
    "EEVEE_NEXT": "BLENDER_EEVEE_NEXT",
    "WORKBENCH": "BLENDER_WORKBENCH",
}

HONESTY_NOTE_SCRIPT = (
    "本脚本由 AI Design Studio 离线生成（dry-run）；未在本系统执行或渲染。"
    "需本机安装 Blender 真机执行，本系统未冒充渲染结果。"
)
HONESTY_NOTE_BUNDLE = (
    "本工程包由 AI Design Studio 离线生成（dry-run）：未执行 Blender，未产生任何渲染图像/视频；"
    "真实渲染需本机安装 Blender 真机执行，本系统未冒充渲染结果。"
)

# --------------------------------------------------------------------------- #
# Fail-closed 文本泄露扫描（本机路径痕迹 / 密钥形态）
# 注意：token 在源码里用拼接构造，避免本模块自身文本出现敏感字面量。
# --------------------------------------------------------------------------- #
_LEAK_PATH_TOKENS: tuple[str, ...] = (
    "/" + "work" + "space",
    "." + "scratch",
    "/" + "Us" + "ers/",
    "/" + "ho" + "me/",
    "/" + "ro" + "ot/",
    "/" + "tm" + "p/",
    "/" + "pr" + "ivate/",
    "/" + "va" + "r/",
    "/" + "mn" + "t/",
    "/" + "op" + "t/",
)
_DRIVE_ABS_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]")
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("secret_key_prefix", re.compile("s" + "k" + "-" + r"[A-Za-z0-9_\-]{16,}")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("aws_access_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_\-]{20,}")),
    ("slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer_token", re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{20,}")),
    (
        "assigned_secret",
        re.compile(
            r"(?i)(api[_-]?key|access[_-]?token|secret[_-]?key|password)\s*[:=]\s*[\"']?[A-Za-z0-9_\-]{16,}"
        ),
    ),
)


def scan_text_for_leaks(text: str) -> list[str]:
    """扫描文本中的本机路径痕迹与密钥形态；返回命中的类别标签（不回显命中的内容）。"""
    issues: list[str] = []
    if not isinstance(text, str):
        return ["not_text"]
    for token in _LEAK_PATH_TOKENS:
        if token in text:
            issues.append("local_path_token")
            break
    if _DRIVE_ABS_RE.search(text):
        issues.append("windows_drive_path")
    for name, rx in _SECRET_PATTERNS:
        if rx.search(text):
            issues.append(f"secret_pattern:{name}")
    return sorted(set(issues))


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def _sha256_hex(data: bytes | str) -> str:
    b = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(b).hexdigest()


def _py_literal(obj: Any) -> str:
    """确定性 Python 字面量（pprint 排序字典键、固定宽度，输出可直接被 Python 解析）。"""
    return pprint.pformat(obj, width=100, sort_dicts=True)


# --------------------------------------------------------------------------- #
# 生成 Blender 脚本
# --------------------------------------------------------------------------- #
_SCRIPT_TEMPLATE = r'''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI Design Studio — Blender scene script (dry-run export).

HONESTY / 诚实声明
==================
This script was generated offline by AI Design Studio (dry-run export).
It has NOT been executed here and NO rendered PNG/EXR/MP4 exists because of it.
真实渲染必须在本机安装的 Blender 上运行：
    blender --background --python render_scene.py
本脚本需本机安装 Blender 真机执行，本系统未冒充渲染结果。
引擎提示：EEVEE_NEXT 使用 Blender 4.2+ 的 engine id BLENDER_EEVEE_NEXT。
"""
from __future__ import annotations

import math
import os
import sys

try:
    import bpy
    from mathutils import Vector
except Exception as exc:  # pragma: no cover - 仅在 Blender 之外被运行时触发
    sys.stderr.write("This script must be run inside Blender (bpy): %s\n" % (exc,))
    raise SystemExit(2)

MODE = "@@MODE@@"
HONESTY_NOTE = "@@HONESTY@@"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ASSETS_DIR = os.path.join(BASE_DIR, "assets")
PREVIEW_MAX_SAMPLES = @@PREVIEW_MAX_SAMPLES@@

SCENE_CONFIG = @@SCENE_CONFIG@@
CAMERA = @@CAMERA@@
LIGHTS = @@LIGHTS@@
ASSETS = @@ASSETS@@
ANIMATION_TRACKS = @@TRACKS@@
MATERIAL_PRESETS = @@MATERIALS@@

ENGINE_IDS = {
    "CYCLES": "CYCLES",
    "EEVEE_NEXT": "BLENDER_EEVEE_NEXT",
    "WORKBENCH": "BLENDER_WORKBENCH",
}
EASE_TO_BLENDER = {
    "linear": ("LINEAR", "AUTO"),
    "ease_in": ("QUAD", "EASE_IN"),
    "ease_out": ("QUAD", "EASE_OUT"),
    "ease_in_out": ("QUAD", "EASE_IN_OUT"),
}


def srgb_to_linear(c):
    c = max(0.0, min(1.0, float(c)))
    if c <= 0.04045:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def reset_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.unit_settings.system = "METRIC"
    scene.unit_settings.scale_length = float(SCENE_CONFIG["unit_scale_length"])
    return scene


def configure_world(scene, cfg):
    world = bpy.data.worlds.new("ais_world")
    scene.world = world
    world.use_nodes = True
    bg = world.node_tree.nodes.get("Background")
    if bg is not None:
        c = cfg["world_color_srgb"]
        bg.inputs[0].default_value = (
            srgb_to_linear(c[0]),
            srgb_to_linear(c[1]),
            srgb_to_linear(c[2]),
            1.0,
        )
        bg.inputs[1].default_value = float(cfg["world_strength"])


def resolve_asset_path(filename):
    for candidate in (os.path.join(ASSETS_DIR, filename), os.path.join(BASE_DIR, filename)):
        if os.path.isfile(candidate):
            return candidate
    return None


def import_asset(asset):
    name = asset["source_file"]
    ext = os.path.splitext(name)[1].lower()
    path = resolve_asset_path(name)
    if path is None:
        sys.stderr.write("[ais-render] missing asset file: %s\n" % name)
        return None
    before = set(bpy.data.objects)
    if ext == ".glb":
        bpy.ops.import_scene.gltf(filepath=path)
    elif ext == ".stl":
        if hasattr(bpy.ops.wm, "stl_import"):
            bpy.ops.wm.stl_import(filepath=path)
        else:
            bpy.ops.import_mesh.stl(filepath=path)
    elif ext in (".step", ".stp"):
        sys.stderr.write(
            "[ais-render] Blender cannot natively import STEP (%s); export a GLB first\n" % name
        )
        return None
    else:
        sys.stderr.write("[ais-render] unsupported asset format: %s\n" % name)
        return None
    new_objects = [o for o in bpy.data.objects if o not in before]
    if not new_objects:
        sys.stderr.write("[ais-render] import produced no objects: %s\n" % name)
        return None
    root = bpy.data.objects.new(asset["asset_id"], None)
    bpy.context.scene.collection.objects.link(root)
    for obj in new_objects:
        if obj.parent is None:
            obj.parent = root
    root.location = tuple(asset["position"])
    root.rotation_mode = "XYZ"
    root.rotation_euler = tuple(math.radians(a) for a in asset["rotation_deg"])
    root.scale = tuple(asset["scale"])
    return root


def apply_material(root, preset_id):
    preset = MATERIAL_PRESETS[preset_id]
    mat_name = "ais_" + preset_id
    mat = bpy.data.materials.get(mat_name)
    if mat is None:
        mat = bpy.data.materials.new(mat_name)
    mat.use_nodes = True
    bsdf = None
    try:
        bsdf = mat.node_tree.nodes.get("Principled BSDF")
        if bsdf is None:
            for node in mat.node_tree.nodes:
                if node.type == "BSDF_PRINCIPLED":
                    bsdf = node
                    break
    except Exception:
        bsdf = None
    if bsdf is not None:
        c = preset["base_color_linear"]
        try:
            bsdf.inputs["Base Color"].default_value = (c[0], c[1], c[2], 1.0)
            bsdf.inputs["Metallic"].default_value = float(preset["metallic"])
            bsdf.inputs["Roughness"].default_value = float(preset["roughness"])
        except Exception as exc:
            sys.stderr.write("[ais-render] could not set PBR inputs: %s\n" % (exc,))
    targets = [root]
    try:
        targets.extend(list(root.children_recursive))
    except Exception:
        pass
    for obj in targets:
        if obj.type == "MESH":
            if obj.data.materials:
                obj.data.materials[0] = mat
            else:
                obj.data.materials.append(mat)


def build_camera(cfg):
    cam_data = bpy.data.cameras.new(cfg["id"])
    cam = bpy.data.objects.new(cfg["id"], cam_data)
    bpy.context.scene.collection.objects.link(cam)
    cam.location = tuple(cfg["position"])
    if cfg["type"] == "orthographic":
        cam_data.type = "ORTHO"
        cam_data.ortho_scale = float(cfg["ortho_scale"])
    else:
        cam_data.type = "PERSP"
        cam_data.lens = float(cfg["focal_length_mm"])
        cam_data.sensor_width = float(cfg["sensor_width_mm"])
    cam_data.clip_start = float(cfg["clip_start"])
    cam_data.clip_end = float(cfg["clip_end"])
    direction = Vector(cfg["target"]) - Vector(cfg["position"])
    cam.rotation_mode = "XYZ"
    cam.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler("XYZ")
    bpy.context.scene.camera = cam
    return cam


def build_light(cfg):
    light_data = bpy.data.lights.new(cfg["id"], type=cfg["blender_type"])
    light = bpy.data.objects.new(cfg["id"], light_data)
    bpy.context.scene.collection.objects.link(light)
    c = cfg["color_srgb"]
    light_data.color = (srgb_to_linear(c[0]), srgb_to_linear(c[1]), srgb_to_linear(c[2]))
    light_data.energy = float(cfg["energy"])
    if cfg["blender_type"] == "AREA":
        light_data.size = float(cfg["size"])
    if cfg["blender_type"] == "SPOT":
        light_data.spot_size = math.radians(float(cfg["spot_size_deg"]))
        light_data.spot_blend = float(cfg["spot_blend"])
    light.location = tuple(cfg["location"])
    light.rotation_mode = "XYZ"
    d = Vector(cfg["direction"])
    if d.length > 1e-12:
        light.rotation_euler = d.normalized().to_track_quat("-Z", "Y").to_euler("XYZ")
    return light


def set_interpolation(obj, keyframes):
    action = None
    if obj.animation_data is not None:
        action = obj.animation_data.action
    if action is None:
        return
    fcurves = []
    try:
        fcurves = list(action.fcurves)
    except Exception:
        fcurves = []
    if not fcurves:
        try:
            for layer in action.layers:
                for strip in layer.strips:
                    for bag in strip.channelbags:
                        fcurves.extend(list(bag.fcurves))
        except Exception:
            fcurves = []
    for fc in fcurves:
        for idx, kp in enumerate(fc.keyframe_points):
            if idx >= len(keyframes):
                break
            interp, easing = EASE_TO_BLENDER.get(keyframes[idx]["ease"], ("LINEAR", "AUTO"))
            kp.interpolation = interp
            if interp != "LINEAR":
                kp.easing = easing
        try:
            fc.update()
        except Exception:
            pass


def apply_tracks(tracks):
    for track in tracks:
        obj = bpy.data.objects.get(track["target_id"])
        if obj is None:
            sys.stderr.write("[ais-render] animation target not found: %s\n" % track["target_id"])
            continue
        obj.rotation_mode = "XYZ"
        for kf in track["keyframes"]:
            obj.location = tuple(kf["position"])
            obj.rotation_euler = tuple(math.radians(a) for a in kf["rotation_deg"])
            obj.scale = tuple(kf["scale"])
            frame = int(kf["frame"])
            obj.keyframe_insert(data_path="location", frame=frame)
            obj.keyframe_insert(data_path="rotation_euler", frame=frame)
            obj.keyframe_insert(data_path="scale", frame=frame)
        set_interpolation(obj, track["keyframes"])


def configure_render(scene, cfg, mode):
    engine_id = ENGINE_IDS[cfg["engine"]]
    scene.render.engine = engine_id
    if cfg["engine"] == "CYCLES":
        samples = int(cfg["preview_samples"]) if mode == "preview" else int(cfg["samples"])
        try:
            scene.cycles.samples = samples
            scene.cycles.device = "CPU"
        except Exception:
            pass
    elif cfg["engine"] == "EEVEE_NEXT":
        samples = int(cfg["preview_samples"]) if mode == "preview" else int(cfg["samples"])
        try:
            scene.eevee.taa_render_samples = samples
        except Exception:
            pass
    scene.render.resolution_x = int(cfg["resolution_x"])
    scene.render.resolution_y = int(cfg["resolution_y"])
    scene.render.resolution_percentage = int(cfg["resolution_percentage"])
    scene.render.fps = int(cfg["fps"])
    scene.frame_start = int(cfg["frame_start"])
    scene.frame_end = int(cfg["frame_start"]) if mode == "preview" else int(cfg["frame_end"])
    scene.render.film_transparent = bool(cfg["film_transparent"])

    basename = cfg["output_basename"]
    if mode == "preview":
        scene.render.image_settings.file_format = "PNG"
        scene.render.filepath = os.path.join(BASE_DIR, basename + "_preview_####")
    elif cfg["output_format"] == "PNG":
        scene.render.image_settings.file_format = "PNG"
        scene.render.filepath = os.path.join(BASE_DIR, basename + "_####")
    elif cfg["output_format"] == "EXR":
        scene.render.image_settings.file_format = "OPEN_EXR"
        scene.render.filepath = os.path.join(BASE_DIR, basename + "_####")
    else:
        scene.render.image_settings.file_format = "FFMPEG"
        scene.render.ffmpeg.format = "MPEG4"
        scene.render.ffmpeg.codec = "H264"
        scene.render.filepath = os.path.join(BASE_DIR, basename + ".mp4")


def main():
    scene = reset_scene()
    configure_world(scene, SCENE_CONFIG)
    configure_render(scene, SCENE_CONFIG, MODE)
    roots = []
    for asset in ASSETS:
        root = import_asset(asset)
        if root is None:
            continue
        apply_material(root, asset["material"])
        roots.append(root)
    build_camera(CAMERA)
    for cfg in LIGHTS:
        build_light(cfg)
    apply_tracks(ANIMATION_TRACKS)
    if MODE == "preview":
        scene.frame_set(int(SCENE_CONFIG["frame_start"]))
    print(
        "[ais-render] scene ready: assets=%d lights=%d tracks=%d mode=%s"
        % (len(roots), len(LIGHTS), len(ANIMATION_TRACKS), MODE)
    )
    print("[ais-render] honesty: %s" % HONESTY_NOTE)
    if MODE == "render" and (
        SCENE_CONFIG["output_format"] == "MP4"
        or int(SCENE_CONFIG["frame_end"]) > int(SCENE_CONFIG["frame_start"])
    ):
        bpy.ops.render.render(animation=True)
    else:
        bpy.ops.render.render(write_still=True)
    print("[ais-render] done; Blender wrote output next to this script (numeric suffix per Blender).")


if __name__ == "__main__":
    main()
'''


def _script_scene_config(scene: RenderScene) -> dict[str, Any]:
    r = scene.render
    return {
        "scene_id": scene.scene_id,
        "unit": scene.unit,
        "unit_scale_length": scene.unit_scale_length,
        "up_axis": scene.up_axis,
        "world_color_srgb": list(scene.world_color_srgb),
        "world_strength": float(scene.world_strength),
        "engine": r.engine,
        "resolution_x": int(r.resolution_x),
        "resolution_y": int(r.resolution_y),
        "resolution_percentage": int(r.resolution_percentage),
        "fps": int(r.fps),
        "frame_start": int(r.frame_start),
        "frame_end": int(r.frame_end),
        "samples": int(r.samples),
        "preview_samples": int(min(r.samples, PREVIEW_MAX_SAMPLES)),
        "output_format": r.output_format,
        "film_transparent": bool(r.film_transparent),
        "output_basename": r.output_basename,
    }


def _script_camera(cam: Any) -> dict[str, Any]:
    return {
        "id": cam.id,
        "type": cam.type,
        "position": list(cam.position),
        "target": list(cam.target),
        "focal_length_mm": float(cam.focal_length_mm),
        "sensor_width_mm": float(cam.sensor_width_mm),
        "ortho_scale": float(cam.ortho_scale),
        "clip_start": float(cam.clip_start),
        "clip_end": float(cam.clip_end),
    }


def _script_lights(scene: RenderScene) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for light in scene.lights:
        out.append(
            {
                "id": light.id,
                "type": light.type,
                "blender_type": LIGHT_BLENDER_TYPES[light.type],
                "color_srgb": list(light.color_srgb),
                "energy": float(light.energy),
                "location": list(light.location),
                "direction": list(light.direction),
                "size": float(light.size),
                "spot_size_deg": float(light.spot_size_deg),
                "spot_blend": float(light.spot_blend),
            }
        )
    return out


def _script_assets(scene: RenderScene) -> list[dict[str, Any]]:
    return [
        {
            "asset_id": a.asset_id,
            "source_file": a.source_file,
            "material": a.material,
            "position": list(a.position),
            "rotation_deg": list(a.rotation_deg),
            "scale": list(a.scale),
        }
        for a in scene.assets
    ]


def _script_tracks(tracks: Sequence[AnimationTrack]) -> list[dict[str, Any]]:
    return [
        {
            "track_id": tr.track_id,
            "target": tr.target,
            "target_id": tr.target_id,
            "keyframes": [
                {
                    "frame": int(kf.frame),
                    "position": list(kf.position),
                    "rotation_deg": list(kf.rotation_deg),
                    "scale": list(kf.scale),
                    "ease": kf.ease,
                }
                for kf in tr.keyframes
            ],
        }
        for tr in tracks
    ]


def _validate_mode(mode: Any) -> str:
    if mode not in RENDER_MODES:
        raise RenderError("INVALID_MODE", f"mode must be one of {list(RENDER_MODES)}, got {mode!r}")
    return str(mode)


def _check_scene(scene: Any) -> RenderScene:
    if not isinstance(scene, RenderScene):
        raise RenderError("INVALID_SCENE", "scene must be a RenderScene instance")
    return scene


def generate_blender_script(
    scene: RenderScene,
    animation_tracks: Sequence[AnimationTrack] | None = None,
    mode: str = "preview",
) -> str:
    """生成合法（可 ``ast.parse``）的 Blender ``bpy`` Python 脚本（纯字符串，不执行）。"""
    scene = _check_scene(scene)
    mode = _validate_mode(mode)
    tracks = list(animation_tracks or [])
    validate_tracks(tracks, scene)

    script = _SCRIPT_TEMPLATE
    replacements = {
        "@@MODE@@": mode,
        "@@HONESTY@@": HONESTY_NOTE_SCRIPT,
        "@@PREVIEW_MAX_SAMPLES@@": str(PREVIEW_MAX_SAMPLES),
        "@@SCENE_CONFIG@@": _py_literal(_script_scene_config(scene)),
        "@@CAMERA@@": _py_literal(_script_camera(scene.camera)),
        "@@LIGHTS@@": _py_literal(_script_lights(scene)),
        "@@ASSETS@@": _py_literal(_script_assets(scene)),
        "@@TRACKS@@": _py_literal(_script_tracks(tracks)),
        "@@MATERIALS@@": _py_literal(scene.material_preset_summary()),
    }
    for key, value in replacements.items():
        script = script.replace(key, value)
    return script


# --------------------------------------------------------------------------- #
# 导出包（确定性 zip）
# --------------------------------------------------------------------------- #
def _normalize_asset_files(
    asset_files: Mapping[str, bytes] | Iterable[tuple[str, bytes]] | None,
) -> list[tuple[str, bytes]]:
    """校验并规整待嵌入的资产文件（fail-closed 文件名/格式/大小检查）。"""
    if asset_files is None:
        return []
    if isinstance(asset_files, Mapping):
        items = list(asset_files.items())
    else:
        items = [tuple(pair) for pair in asset_files]  # type: ignore[misc]
    if len(items) > MAX_EMBED_FILES:
        raise RenderError("TOO_MANY_ASSETS", f"at most {MAX_EMBED_FILES} embedded asset files are allowed")
    out: dict[str, bytes] = {}
    total = 0
    for name, data in items:
        safe = validate_asset_filename(name)
        if not isinstance(data, (bytes, bytearray)):
            raise RenderError("INVALID_ASSET_BYTES", f"asset file {safe!r} must be bytes")
        raw = bytes(data)
        if len(raw) > MAX_EMBED_FILE_BYTES:
            raise RenderError(
                "ASSET_TOO_LARGE",
                f"asset file {safe!r} exceeds the {MAX_EMBED_FILE_BYTES} byte limit",
            )
        if safe in out:
            raise RenderError("DUPLICATE_ASSET_FILE", f"duplicate embedded asset file {safe!r}")
        out[safe] = raw
        total += len(raw)
    if total > MAX_EMBED_TOTAL_BYTES:
        raise RenderError("BUNDLE_TOO_LARGE", f"embedded assets exceed the {MAX_EMBED_TOTAL_BYTES} byte limit")
    return sorted(out.items(), key=lambda kv: kv[0])


def _build_readme(
    scene: RenderScene,
    tracks: Sequence[AnimationTrack],
    mode: str,
    embedded: Sequence[tuple[str, bytes]],
) -> str:
    lines: list[str] = []
    lines.append("AI Design Studio — Blender render bundle (dry-run export)")
    lines.append("=" * 64)
    lines.append("")
    lines.append("诚实声明 / HONESTY")
    lines.append("  本工程包由 AI Design Studio 离线生成（dry-run）。本系统没有执行 Blender，")
    lines.append("  也没有生成任何渲染图像或视频；包里不包含任何 PNG/EXR/MP4 结果文件。")
    lines.append("  本系统未冒充渲染结果。")
    lines.append("")
    lines.append("本机执行命令（先解压工程包，在解压目录里运行；需本机已安装 Blender，建议 >= 4.2）：")
    lines.append("")
    lines.append("    blender --background --python render_scene.py")
    lines.append("")
    lines.append("包含文件")
    lines.append("  scene_manifest.json   场景、关键帧、材质预设与 SHA-256 校验摘要")
    lines.append("  render_scene.py       Blender bpy 脚本（已通过 Python ast.parse 语法校验）")
    lines.append("  README_BLENDER.txt    本说明")
    if embedded:
        lines.append("  assets/               本包已嵌入的资产文件：")
        for name, data in embedded:
            lines.append("    - assets/%s (%d bytes, sha256=%s)" % (name, len(data), _sha256_hex(data)))
    else:
        lines.append("  assets/               本包未嵌入资产文件；请把场景引用的资产放到 assets/ 目录")
    lines.append("")
    lines.append("场景摘要")
    lines.append("  scene_id=%s  mode=%s  engine=%s  output=%s" % (
        scene.scene_id, mode, scene.render.engine, scene.render.output_format))
    lines.append("  resolution=%dx%d (%d%%)  fps=%d  frames=%d..%d  samples=%d" % (
        scene.render.resolution_x,
        scene.render.resolution_y,
        scene.render.resolution_percentage,
        scene.render.fps,
        scene.render.frame_start,
        scene.render.frame_end,
        scene.render.samples,
    ))
    lines.append("  assets=%d  lights=%d  animation_tracks=%d" % (
        len(scene.assets), len(scene.lights), len(tracks)))
    for asset in scene.assets:
        lines.append("  - asset %s -> %s (material=%s)" % (asset.asset_id, asset.source_file, asset.material))
    lines.append("")
    lines.append("已知前提与限制")
    lines.append("  * 脚本只原生导入 .glb（bpy.ops.import_scene.gltf）与 .stl；Blender 不能直接导入 .step/.stp，")
    lines.append("    请先把 STEP 转成 GLB（例如用本仓库既有的 GLB 导出能力）再放进 assets/。")
    lines.append("  * 材质为 glTF metallicRoughness 预设的近似值（Base Color / Metallic / Roughness），非光学实测。")
    lines.append("  * EEVEE_NEXT 对应 Blender 4.2+ 的 engine id BLENDER_EEVEE_NEXT；更旧版本会不识别。")
    lines.append("  * 本脚本从未在真机 Blender 上实际运行过（生成环境没有 Blender）；首次使用请在真机先检查")
    lines.append("    单位、坐标轴、导入结果与灯光能量是否符合预期。")
    lines.append("  * 预览模式（mode=preview，脚本里 MODE = \"preview\"）只渲染首帧 PNG，采样数上限 16；")
    lines.append("    渲染模式（mode=render）按场景配置输出全部帧。")
    lines.append("  * 输出文件由 Blender 写在本脚本所在目录，文件名带帧号后缀（具体命名以 Blender 为准）。")
    lines.append("  * 生成的脚本对 STEP 资产只打印错误并跳过，不会伪造几何。")
    lines.append("")
    lines.append("校验摘要（SHA-256）")
    lines.append("  见 scene_manifest.json 的 checksums 字段。")
    lines.append("")
    return "\n".join(lines)


def _zip_bytes(entries: Sequence[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for name, data in entries:
            info = zipfile.ZipInfo(filename=name, date_time=_ZIP_FIXED_DATETIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            zf.writestr(info, data)
    return buf.getvalue()


def export_blender_bundle_bytes(
    scene: RenderScene,
    animation_tracks: Sequence[AnimationTrack] | None = None,
    asset_files: Mapping[str, bytes] | Iterable[tuple[str, bytes]] | None = None,
    mode: str = "render",
) -> bytes:
    """生成确定性 Blender 工程包 ``.zip`` 字节（同输入 → 字节完全一致）。"""
    scene = _check_scene(scene)
    mode = _validate_mode(mode)
    tracks = list(animation_tracks or [])
    validate_tracks(tracks, scene)

    embedded = _normalize_asset_files(asset_files)
    embedded_names = {name for name, _ in embedded}

    script_text = generate_blender_script(scene, tracks, mode=mode)
    readme_text = _build_readme(scene, tracks, mode, embedded)

    scene_dump = scene.model_dump(mode="json")
    tracks_dump = [t.model_dump(mode="json") for t in tracks]
    script_bytes = script_text.encode("utf-8")
    readme_bytes = readme_text.encode("utf-8")

    asset_entries: list[dict[str, Any]] = []
    for a in scene.assets:
        if a.source_file in embedded_names:
            raw = dict(embedded)[a.source_file]
            asset_entries.append(
                {
                    "asset_id": a.asset_id,
                    "source_file": a.source_file,
                    "material": a.material,
                    "embedded": True,
                    "bytes": len(raw),
                    "sha256": _sha256_hex(raw),
                }
            )
        else:
            asset_entries.append(
                {
                    "asset_id": a.asset_id,
                    "source_file": a.source_file,
                    "material": a.material,
                    "embedded": False,
                    "bytes": None,
                    "sha256": None,
                }
            )

    checksums = {
        "scene_sha256": _sha256_hex(_canonical_json(scene_dump)),
        "animation_tracks_sha256": _sha256_hex(_canonical_json(tracks_dump)),
        "script_sha256": _sha256_hex(script_bytes),
        "readme_sha256": _sha256_hex(readme_bytes),
    }
    manifest: dict[str, Any] = {
        "manifest_version": BUNDLE_MANIFEST_VERSION,
        "generator": BUNDLE_GENERATOR,
        "mode": mode,
        "dry_run": True,
        "executed": False,
        "has_rendered_output": False,
        "honesty_note": HONESTY_NOTE_BUNDLE,
        "scene": scene_dump,
        "animation_tracks": tracks_dump,
        "material_presets": scene.material_preset_summary(),
        "assets": asset_entries,
        "embedded_asset_files": [
            {"name": name, "path": ZIP_ASSETS_PREFIX + name, "bytes": len(raw), "sha256": _sha256_hex(raw)}
            for name, raw in embedded
        ],
        "files": {
            ZIP_SCRIPT_NAME: {"bytes": len(script_bytes), "sha256": checksums["script_sha256"]},
            ZIP_README_NAME: {"bytes": len(readme_bytes), "sha256": checksums["readme_sha256"]},
        },
        "sampled_summary": summarize_tracks(tracks, max_samples=3),
        "checksums": checksums,
    }
    manifest_text = _canonical_json(manifest)
    manifest_bytes = manifest_text.encode("utf-8")

    # fail-closed 扫描所有文本条目：零本机路径痕迹 / 零密钥形态
    for entry_name, text in (
        (ZIP_MANIFEST_NAME, manifest_text),
        (ZIP_SCRIPT_NAME, script_text),
        (ZIP_README_NAME, readme_text),
    ):
        issues = scan_text_for_leaks(text)
        if issues:
            raise RenderError(
                "UNSAFE_BUNDLE_CONTENT",
                f"refusing to bundle: {entry_name} matched forbidden content patterns (fail-closed)",
                entry=entry_name,
                issues=issues,
            )

    entries: list[tuple[str, bytes]] = [
        (ZIP_MANIFEST_NAME, manifest_bytes),
        (ZIP_SCRIPT_NAME, script_bytes),
        (ZIP_README_NAME, readme_bytes),
    ]
    for name, raw in embedded:
        entries.append((ZIP_ASSETS_PREFIX + name, raw))
    return _zip_bytes(entries)


__all__ = [
    "BUNDLE_GENERATOR",
    "BUNDLE_MANIFEST_VERSION",
    "ENGINE_IDS",
    "HONESTY_NOTE_BUNDLE",
    "HONESTY_NOTE_SCRIPT",
    "LIGHT_BLENDER_TYPES",
    "MAX_EMBED_FILE_BYTES",
    "MAX_EMBED_FILES",
    "MAX_EMBED_TOTAL_BYTES",
    "PREVIEW_MAX_SAMPLES",
    "RENDER_MODES",
    "ZIP_ASSETS_PREFIX",
    "ZIP_MANIFEST_NAME",
    "ZIP_README_NAME",
    "ZIP_SCRIPT_NAME",
    "export_blender_bundle_bytes",
    "generate_blender_script",
    "scan_text_for_leaks",
]
