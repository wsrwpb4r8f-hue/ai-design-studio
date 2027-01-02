"""选项 B 第四棒：动画 / 渲染 / Blender 导出框架 单测。

覆盖：
  * 场景与渲染契约：CameraSpec / LightSpec / RenderSettings / SceneAsset / RenderScene 正负例
    （退化相机、非法分辨率/fps/颜色/能量/裁剪面、重名资产、非法文件名、未知材质、多余字段）；
  * 预设工厂：``make_studio_scene`` 三点布光 + 棚拍相机；``make_turntable_scene`` 转台帧范围；
  * 关键帧与插值：帧号单调/非负/无重复校验，4 种缓动曲线精确值、边界钳制、确定性采样；
  * 纯数学预设：``turntable`` 首尾闭环、``exploded_view`` 位移精确匹配 + 回放合拢、
    ``camera_orbit`` 到 target 距离恒定 ≤1e-6 且 look-at 指向 target；
  * ``probe.py``：当前环境诚实 available=false；mock 已安装 / 版本过旧 / 损坏输出 / 超时 / 非零退出；
  * ``generate_blender_script``：``ast.parse`` 语法校验、关键 bpy 构造、诚实声明、零泄露、确定性；
  * ``export_blender_bundle_bytes``：字节级确定性、zip 结构、manifest 校验摘要、真实 GLB 字节嵌入、
    安全净化 fail-closed、泄露扫描；
  * HTTP API：status / plan / export-bundle / execute（默认 403，开开关无 Blender 503；
    C5 起开关打开且探测到 Blender 时真执行——mock 一个不存在的可执行路径诚实失败 502，绝不假成功）；
    既有端点不受影响；
  * 新文件无本机绝对路径与密钥形态。
"""

from __future__ import annotations

import ast
import base64
import hashlib
import io
import json
import math
import os
import subprocess
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from ais.api_render import MODULE_NAME as API_MODULE_NAME
from ais.api_render import RENDER_EXECUTION_ENV
from ais.config import load_settings
from ais.export.glb import MATERIAL_PRESETS, export_glb_from_mesh
from ais.render.animation import (
    EASE_MODES,
    AnimationTrack,
    Keyframe,
    apply_ease,
    camera_orbit_animation,
    evaluate_track,
    exploded_view_animation,
    look_at_euler_xyz_deg,
    summarize_tracks,
    turntable_animation,
    validate_tracks,
)
from ais.render.blender_export import (
    BUNDLE_MANIFEST_VERSION,
    HONESTY_NOTE_BUNDLE,
    HONESTY_NOTE_SCRIPT,
    ZIP_ASSETS_PREFIX,
    ZIP_MANIFEST_NAME,
    ZIP_README_NAME,
    ZIP_SCRIPT_NAME,
    export_blender_bundle_bytes,
    generate_blender_script,
    scan_text_for_leaks,
)
from ais.render.errors import RenderError
from ais.render.probe import (
    MINIMUM_SUPPORTED_VERSION,
    REASON_NOT_FOUND,
    REASON_PROBE_FAILED,
    REASON_VERSION_TOO_OLD,
    REASON_VERSION_UNPARSEABLE,
    BlenderRuntimeStatus,
    common_blender_candidates,
    parse_blender_version,
    probe_blender,
)
from ais.render.scene import (
    MATERIAL_PRESET_IDS,
    CameraSpec,
    LightSpec,
    RenderScene,
    RenderSettings,
    SceneAsset,
    make_studio_scene,
    make_turntable_scene,
    scene_from_dict,
    validation_issues,
)
from ais.server import create_app

# 用拼接构造禁用词，避免本测试文件自身包含这些字面量
_FORBIDDEN_PATH_TOKENS = (
    "/work" + "space",
    "." + "scratch",
    "/Us" + "ers/",
    "C" + ":" + chr(92),
    "s" + "k-",
)

EXPECTED_PRESETS = ["aluminum_6061", "brass_c360", "pla_matte", "steel_304", "steel_q235", "titanium_gr5"]


# --------------------------------------------------------------------------- #
# 0) 工具
# --------------------------------------------------------------------------- #
def _tiny_glb_bytes() -> bytes:
    """用仓库既有 GLB 导出器从内存立方体（mm）生成一份真实 .glb 字节。"""
    verts = [
        (0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0),
        (0, 0, 10), (10, 0, 10), (10, 10, 10), (0, 10, 10),
    ]
    faces = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5),
        (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7),
    ]
    res = export_glb_from_mesh(verts, faces, material="aluminum_6061", name="cube10")
    data = res.glb
    assert isinstance(data, (bytes, bytearray)) and bytes(data[:4]) == b"glTF"
    return bytes(data)


def _sample_scene_with_asset() -> RenderScene:
    return make_studio_scene(
        assets=[
            {
                "asset_id": "part_a",
                "source_file": "part_a.glb",
                "material": "steel_304",
                "position": [0.1, 0.2, 0.3],
                "rotation_deg": [0.0, 0.0, 15.0],
                "scale": [1.0, 1.0, 1.0],
            },
            {
                "asset_id": "part_b",
                "source_file": "part_b.stl",
                "material": "pla_matte",
                "position": [-0.2, 0.0, 0.1],
            },
        ],
        frame_end=120,
    )


# --------------------------------------------------------------------------- #
# 1) 场景契约正负例
# --------------------------------------------------------------------------- #
def test_studio_scene_factory_three_point_and_camera():
    scene = make_studio_scene("bracket.glb", material="aluminum_6061")
    assert scene.scene_id == "studio_scene"
    assert scene.asset_ids == ["part_main"]
    assert scene.assets[0].source_file == "bracket.glb"
    assert scene.assets[0].material == "aluminum_6061"
    assert len(scene.lights) == 3
    assert {light.id for light in scene.lights} == {"light_key", "light_fill", "light_rim"}
    assert all(light.type == "area" for light in scene.lights)
    # 三点灯都朝棚拍目标点照射（方向 = normalize(target - location)）
    target = scene.camera.target
    for light in scene.lights:
        d = [target[i] - light.location[i] for i in range(3)]
        n = math.sqrt(sum(x * x for x in d))
        for i in range(3):
            assert light.direction[i] == pytest.approx(d[i] / n, abs=1e-9)
        assert light.energy > 0
    assert scene.camera.type == "perspective"
    assert scene.camera.focal_length_mm == 50.0
    assert scene.camera.sensor_width_mm == 36.0
    assert scene.render.engine == "CYCLES"
    assert scene.render.output_format == "PNG"
    assert scene.render.frame_start == 1 and scene.render.frame_end == 1

    # 参数冲突：source_file 与 assets 同时给出
    with pytest.raises(RenderError) as ei:
        make_studio_scene("a.glb", assets=[{"asset_id": "x", "source_file": "b.glb"}])
    assert ei.value.code == "INVALID_PARAMETER"


def test_turntable_scene_factory_frame_range_and_defaults():
    scene = make_turntable_scene("rotor.glb", frames=90, fps=30)
    assert scene.scene_id == "turntable_scene"
    assert scene.render.frame_start == 1
    assert scene.render.frame_end == 90
    assert scene.frame_count == 90
    assert scene.render.fps == 30
    assert scene.render.engine == "EEVEE_NEXT"
    assert scene.render.output_format == "MP4"
    assert len(scene.lights) == 3
    # 相机在 -Y 一侧俯视（转台展示机位）
    assert scene.camera.position[1] < 0 and scene.camera.position[2] > 0

    for bad in (1, 0, -5, True, "120"):
        with pytest.raises(RenderError) as ei:
            make_turntable_scene("rotor.glb", frames=bad)  # type: ignore[arg-type]
        assert ei.value.code == "INVALID_PARAMETER"


def test_scene_roundtrip_json_and_materials_summary():
    scene = _sample_scene_with_asset()
    dumped = scene.model_dump(mode="json")
    text = json.dumps(dumped, ensure_ascii=False, sort_keys=True)
    assert "part_a.glb" in text and "steel_304" in text
    reloaded = RenderScene.model_validate(dumped)
    assert reloaded.model_dump(mode="json") == dumped
    summary = scene.material_preset_summary()
    assert sorted(summary) == ["pla_matte", "steel_304"]
    for mid, meta in summary.items():
        preset = MATERIAL_PRESETS[mid]
        assert meta["metallic"] == float(preset.metallic)
        assert meta["roughness"] == float(preset.roughness)
        assert meta["base_color_linear"] == [float(x) for x in preset.base_color_linear]
    assert scene.used_materials() == ["pla_matte", "steel_304"]
    assert scene.unit_scale_length == 1.0
    assert RenderScene(unit="mm").unit_scale_length == 0.001
    assert scene.asset_by_id("part_b").source_file == "part_b.stl"
    assert scene.asset_by_id("nope") is None


def test_camera_validation_positive_and_negative():
    cam = CameraSpec(position=(0, -5, 1), target=(0, 0, 0), focal_length_mm=35, sensor_width_mm=24)
    assert cam.type == "perspective"
    ortho = CameraSpec(type="orthographic", position=(0, -5, 0), target=(0, 0, 0), ortho_scale=4.0)
    assert ortho.type == "orthographic" and ortho.ortho_scale == 4.0

    # 退化：position == target
    with pytest.raises(ValidationError) as ei:
        CameraSpec(position=(0.1, 0.2, 0.3), target=(0.1, 0.2, 0.3))
    assert ei.value.errors()[0]["type"] == "camera_degenerate"
    # 退化：视线与世界 Z 轴平行（look-at 上方向退化）
    with pytest.raises(ValidationError) as ei:
        CameraSpec(position=(0, 0, 5), target=(0, 0, 0))
    assert ei.value.errors()[0]["type"] == "camera_up_parallel"
    # 非法焦距 / sensor / 裁剪面 / ortho_scale
    for kwargs, typ in (
        ({"focal_length_mm": 0.0}, "number_out_of_range"),
        ({"focal_length_mm": 5000.0}, "number_out_of_range"),
        ({"focal_length_mm": float("nan")}, "non_finite_number"),
        ({"sensor_width_mm": 1.0}, "number_out_of_range"),
        ({"sensor_width_mm": 500.0}, "number_out_of_range"),
        ({"clip_start": 0.0}, "number_out_of_range"),
        ({"clip_start": 10.0, "clip_end": 5.0}, "clip_range_invalid"),
        ({"clip_end": 0.0}, "number_out_of_range"),
        ({"ortho_scale": 0.0}, "number_out_of_range"),
        ({"type": "fisheye"}, "literal_error"),
        ({"position": [0, 0]}, "invalid_vec3"),
        ({"position": [0, True, 0]}, "invalid_number"),
        ({"extra_field": 1}, "extra_forbidden"),
    ):
        with pytest.raises(ValidationError) as ei:
            CameraSpec(**kwargs)
        assert ei.value.errors()[0]["type"] == typ, (kwargs, ei.value.errors()[0])


def test_light_validation_positive_and_negative():
    for t in ("sun", "area", "point", "spot"):
        light = LightSpec(id="l_" + t, type=t)
        assert light.type == t
    point = LightSpec(type="point", direction=(0, 0, 0))  # point 各向同性，方向可为 0
    assert point.type == "point"

    for kwargs, typ in (
        ({"color_srgb": (1.2, 0.0, 0.0)}, "color_out_of_range"),
        ({"color_srgb": (-0.1, 0.5, 0.5)}, "color_out_of_range"),
        ({"color_srgb": (float("nan"), 0.5, 0.5)}, "non_finite_number"),
        ({"color_srgb": (0.5, 0.5)}, "invalid_vec3"),
        ({"energy": 0.0}, "energy_out_of_range"),
        ({"energy": -5.0}, "energy_out_of_range"),
        ({"energy": 1e9}, "energy_out_of_range"),
        ({"type": "laser"}, "literal_error"),
        ({"type": "sun", "direction": (0, 0, 0)}, "light_direction_degenerate"),
        ({"type": "spot", "direction": (0, 0, 0)}, "light_direction_degenerate"),
        ({"type": "area", "direction": (0, 0, 0)}, "light_direction_degenerate"),
        ({"spot_size_deg": 0.5}, "number_out_of_range"),
        ({"spot_size_deg": 181.0}, "number_out_of_range"),
        ({"spot_blend": 1.5}, "number_out_of_range"),
        ({"size": 0.0}, "number_out_of_range"),
        ({"id": "bad id!"}, "invalid_identifier"),
        ({"unknown": 1}, "extra_forbidden"),
    ):
        with pytest.raises(ValidationError) as ei:
            LightSpec(**kwargs)
        assert ei.value.errors()[0]["type"] == typ, (kwargs, ei.value.errors()[0])


def test_render_settings_validation_boundaries_and_negative():
    for rx, ry in ((64, 64), (7680, 7680), (1920, 1080)):
        s = RenderSettings(resolution_x=rx, resolution_y=ry)
        assert s.resolution_x == rx and s.resolution_y == ry
    for fps in (1, 120):
        assert RenderSettings(fps=fps).fps == fps
    for fmt in ("PNG", "EXR", "MP4"):
        assert RenderSettings(output_format=fmt).output_format == fmt
    for eng in ("CYCLES", "EEVEE_NEXT", "WORKBENCH"):
        assert RenderSettings(engine=eng).engine == eng
    s = RenderSettings(frame_start=10, frame_end=10, film_transparent=True, samples=1)
    assert s.frame_end == 10 and s.film_transparent is True
    assert RenderSettings(samples=65536).samples == 65536

    for kwargs, typ in (
        ({"resolution_x": 63}, "number_out_of_range"),
        ({"resolution_y": 7681}, "number_out_of_range"),
        ({"resolution_x": True}, "invalid_integer"),
        ({"resolution_x": 640.5}, "invalid_integer"),
        ({"fps": 0}, "number_out_of_range"),
        ({"fps": 121}, "number_out_of_range"),
        ({"samples": 0}, "number_out_of_range"),
        ({"samples": 65537}, "number_out_of_range"),
        ({"resolution_percentage": 0}, "number_out_of_range"),
        ({"resolution_percentage": 101}, "number_out_of_range"),
        ({"frame_start": -1}, "number_out_of_range"),
        ({"frame_start": 10, "frame_end": 9}, "frame_range_invalid"),
        ({"output_format": "JPEG"}, "literal_error"),
        ({"engine": "LUXCORE"}, "literal_error"),
        ({"output_basename": "../evil"}, "invalid_output_basename"),
        ({"output_basename": "a/b"}, "invalid_output_basename"),
        ({"output_basename": ""}, "invalid_output_basename"),
        ({"unknown": True}, "extra_forbidden"),
    ):
        with pytest.raises(ValidationError) as ei:
            RenderSettings(**kwargs)
        assert ei.value.errors()[0]["type"] == typ, (kwargs, ei.value.errors()[0])


def test_asset_validation_materials_and_filenames():
    # 6 个 PBR 预设全部接受 + 别名解析到规范 id
    assert list(MATERIAL_PRESET_IDS) == EXPECTED_PRESETS
    for mid in EXPECTED_PRESETS:
        a = SceneAsset(asset_id="p", source_file="p.glb", material=mid)
        assert a.material == mid
    assert SceneAsset(asset_id="p", source_file="p.glb", material="aluminum_6061_t6").material == "aluminum_6061"
    assert SceneAsset(asset_id="p", source_file="p.stl", material="PLA").material == "pla_matte"
    for ext in (".glb", ".stl", ".step", ".stp", ".GLB"):
        assert SceneAsset(asset_id="p", source_file="part_01" + ext).source_file.endswith(ext)

    for kwargs, typ in (
        ({"asset_id": "a", "source_file": "p.glb", "material": "unobtainium"}, "unknown_material"),
        ({"asset_id": "a", "source_file": "p.glb", "material": ""}, "unknown_material"),
        ({"asset_id": "a", "source_file": "p.obj"}, "unsupported_asset_format"),
        ({"asset_id": "a", "source_file": "p.glb", "scale": [1, 0, 1]}, "scale_out_of_range"),
        ({"asset_id": "a", "source_file": "p.glb", "scale": [1, -1, 1]}, "scale_out_of_range"),
        ({"asset_id": "a", "source_file": "p.glb", "position": [0, float("inf"), 0]}, "non_finite_number"),
        ({"asset_id": "bad id", "source_file": "p.glb"}, "invalid_identifier"),
        ({"asset_id": "a", "source_file": "/" + "tmp" + "/part.glb"}, "unsafe_asset_filename"),
        ({"asset_id": "a", "source_file": "../part.glb"}, "unsafe_asset_filename"),
        ({"asset_id": "a", "source_file": "dir/part.glb"}, "unsafe_asset_filename"),
        ({"asset_id": "a", "source_file": "dir" + chr(92) + "part.glb"}, "unsafe_asset_filename"),
        ({"asset_id": "a", "source_file": "C" + ":/part.glb"}, "unsafe_asset_filename"),
        ({"asset_id": "a", "source_file": "part\x00.glb"}, "unsafe_asset_filename"),
        ({"asset_id": "a", "source_file": ""}, "invalid_asset_filename"),
        ({"asset_id": "a", "source_file": "a b.glb"}, "invalid_asset_filename"),
        ({"asset_id": "a", "source_file": "p.glb", "extra": 1}, "extra_forbidden"),
    ):
        with pytest.raises(ValidationError) as ei:
            SceneAsset(**kwargs)
        assert ei.value.errors()[0]["type"] == typ, (kwargs, ei.value.errors()[0])


def test_scene_duplicate_identifier_validation():
    def asset(aid, fname):
        return {"asset_id": aid, "source_file": fname}

    with pytest.raises(ValidationError) as ei:
        RenderScene(assets=[asset("dup", "a.glb"), asset("dup", "b.glb")])
    assert ei.value.errors()[0]["type"] == "duplicate_asset_id"

    light = {"id": "light_x", "type": "point"}
    with pytest.raises(ValidationError) as ei:
        RenderScene(lights=[light, dict(light)])
    assert ei.value.errors()[0]["type"] == "duplicate_light_id"

    with pytest.raises(ValidationError) as ei:
        RenderScene(assets=[asset("camera_main", "a.glb")])
    assert ei.value.errors()[0]["type"] == "duplicate_identifier"

    with pytest.raises(ValidationError) as ei:
        RenderScene(assets=[asset("x", "a.glb")], lights=[{"id": "x", "type": "point"}])
    assert ei.value.errors()[0]["type"] == "duplicate_identifier"

    with pytest.raises(ValidationError) as ei:
        RenderScene(lights=[{"id": "camera_main", "type": "point"}])
    assert ei.value.errors()[0]["type"] == "duplicate_identifier"

    with pytest.raises(ValidationError) as ei:
        RenderScene(world_color_srgb=(0.5, 1.5, 0.0))
    assert ei.value.errors()[0]["type"] == "color_out_of_range"

    with pytest.raises(ValidationError) as ei:
        RenderScene(scene_id="bad/id")
    assert ei.value.errors()[0]["type"] == "invalid_identifier"

    with pytest.raises(ValidationError) as ei:
        RenderScene(unknown_top_level=1)
    assert ei.value.errors()[0]["type"] == "extra_forbidden"


def test_scene_from_dict_wraps_validation_issues():
    with pytest.raises(RenderError) as ei:
        scene_from_dict({"camera": {"position": [0, 0, 0], "target": [0, 0, 0]}})
    err = ei.value
    assert err.code == "INVALID_SCENE"
    assert err.details["issues"][0]["type"] == "camera_degenerate"
    assert err.details["issues"][0]["loc"].startswith("camera")

    with pytest.raises(RenderError) as ei2:
        scene_from_dict("not a dict")
    assert ei2.value.code == "INVALID_SCENE"

    # 合法 dict 正常构建 + validation_issues 可序列化
    scene = scene_from_dict(json.loads(json.dumps(make_studio_scene("a.glb").model_dump(mode="json"))))
    assert isinstance(scene, RenderScene)
    try:
        CameraSpec(position=(0, 0, 0), target=(0, 0, 0))
    except ValidationError as exc:
        issues = validation_issues(exc)
        assert json.loads(json.dumps(issues))[0]["type"] == "camera_degenerate"


# --------------------------------------------------------------------------- #
# 2) 缓动曲线与关键帧采样
# --------------------------------------------------------------------------- #
def test_easing_curves_exact_values_and_monotonic():
    expected = {
        "linear": [0.0, 0.25, 0.5, 0.75, 1.0],
        "ease_in": [0.0, 0.0625, 0.25, 0.5625, 1.0],
        "ease_out": [0.0, 0.4375, 0.75, 0.9375, 1.0],
        "ease_in_out": [0.0, 0.125, 0.5, 0.875, 1.0],
    }
    assert tuple(expected) == EASE_MODES
    xs = (0.0, 0.25, 0.5, 0.75, 1.0)
    for ease, vals in expected.items():
        for x, want in zip(xs, vals):
            assert apply_ease(x, ease) == pytest.approx(want, abs=1e-12)
        # 单调递增 + 101 点扫描
        prev = -1.0
        for k in range(101):
            v = apply_ease(k / 100.0, ease)
            assert 0.0 <= v <= 1.0
            assert v >= prev - 1e-15
            prev = v
    # 越界钳制
    assert apply_ease(-1.0, "ease_in") == 0.0
    assert apply_ease(2.0, "ease_out") == 1.0
    # 非法输入
    with pytest.raises(RenderError):
        apply_ease(0.5, "bounce")
    with pytest.raises(RenderError):
        apply_ease(float("nan"), "linear")
    with pytest.raises(RenderError):
        apply_ease(True, "linear")  # type: ignore[arg-type]


def test_evaluate_track_linear_boundary_clamp_and_float_frame():
    track = AnimationTrack(
        target="asset",
        target_id="part_main",
        keyframes=[
            {"frame": 10, "position": [0, 0, 0], "rotation_deg": [0, 0, 0], "scale": [1, 1, 1]},
            {"frame": 20, "position": [10, -4, 2], "rotation_deg": [0, 0, 90], "scale": [2, 2, 2]},
        ],
    )
    assert track.track_id == "asset:part_main"
    # 边界钳制
    p0 = evaluate_track(track, 0)
    assert p0.position == (0.0, 0.0, 0.0) and p0.frame == 0.0
    p_neg = evaluate_track(track, -100)
    assert p_neg.position == (0.0, 0.0, 0.0)
    p_end = evaluate_track(track, 999)
    assert p_end.position == (10.0, -4.0, 2.0) and p_end.rotation_deg == (0.0, 0.0, 90.0)
    # 线性中点 / 1/4 点 / 小数帧
    pm = evaluate_track(track, 15)
    assert pm.position == pytest.approx((5.0, -2.0, 1.0), abs=1e-12)
    assert pm.rotation_deg == pytest.approx((0.0, 0.0, 45.0), abs=1e-12)
    assert pm.scale == pytest.approx((1.5, 1.5, 1.5), abs=1e-12)
    pq = evaluate_track(track, 12.5)
    assert pq.position == pytest.approx((2.5, -1.0, 0.5), abs=1e-12)
    assert evaluate_track(track, 10).position == (0.0, 0.0, 0.0)
    assert evaluate_track(track, 20).position == (10.0, -4.0, 2.0)
    assert pq.to_dict()["position"] == [2.5, -1.0, 0.5]
    # 非法帧号
    for bad in (float("nan"), float("inf"), True, "10"):
        with pytest.raises(RenderError):
            evaluate_track(track, bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "ease,mid_u",
    [("linear", 0.5), ("ease_in", 0.25), ("ease_out", 0.75), ("ease_in_out", 0.5)],
)
def test_evaluate_track_applies_keyframe_ease(ease, mid_u):
    track = AnimationTrack(
        target="asset",
        target_id="p",
        keyframes=[
            {"frame": 0, "position": [0, 0, 0], "ease": ease},
            {"frame": 10, "position": [8, 0, 0], "ease": "linear"},
            {"frame": 20, "position": [8, 4, 0], "ease": "linear"},
        ],
    )
    mid = evaluate_track(track, 5)
    assert mid.position[0] == pytest.approx(8.0 * mid_u, abs=1e-12)
    # 第二段（linear）中点：x 保持 8，y 走到 2
    mid2 = evaluate_track(track, 15)
    assert mid2.position == pytest.approx((8.0, 2.0, 0.0), abs=1e-12)
    # ease_out 的 25% 处 = 0.4375
    if ease == "ease_out":
        q = evaluate_track(track, 2.5)
        assert q.position[0] == pytest.approx(8.0 * 0.4375, abs=1e-12)


def test_keyframe_and_track_validation_negative():
    # 负帧号
    with pytest.raises(ValidationError) as ei:
        Keyframe(frame=-1)
    assert ei.value.errors()[0]["type"] == "number_out_of_range"
    # 帧号必须整数、拒绝 bool
    with pytest.raises(ValidationError) as ei:
        Keyframe(frame=True)
    assert ei.value.errors()[0]["type"] == "invalid_integer"
    with pytest.raises(ValidationError) as ei:
        Keyframe(frame=1.5)
    assert ei.value.errors()[0]["type"] == "invalid_integer"
    # 非法 ease
    with pytest.raises(ValidationError) as ei:
        Keyframe(ease="bounce")
    assert ei.value.errors()[0]["type"] == "literal_error"
    # 关键帧 scale 必须 >0
    with pytest.raises(ValidationError):
        Keyframe(scale=(0, 1, 1))

    # 重复帧
    with pytest.raises(ValidationError) as ei:
        AnimationTrack(target_id="p", keyframes=[{"frame": 5}, {"frame": 5}])
    assert ei.value.errors()[0]["type"] == "duplicate_keyframe_frame"
    # 非单调递减
    with pytest.raises(ValidationError) as ei:
        AnimationTrack(target_id="p", keyframes=[{"frame": 5}, {"frame": 3}])
    assert ei.value.errors()[0]["type"] == "non_monotonic_keyframes"
    # 空关键帧列表
    with pytest.raises(ValidationError):
        AnimationTrack(target_id="p", keyframes=[])
    # 非法 target / target_id
    with pytest.raises(ValidationError):
        AnimationTrack(target="world", target_id="p", keyframes=[{"frame": 0}])
    with pytest.raises(ValidationError) as ei:
        AnimationTrack(target_id="bad id", keyframes=[{"frame": 0}])
    assert ei.value.errors()[0]["type"] == "invalid_identifier"
    # 自定义 track_id 保留；多余字段拒绝
    tr = AnimationTrack(track_id="my_track", target="camera", target_id="cam", keyframes=[{"frame": 0}])
    assert tr.track_id == "my_track" and tr.target == "camera"
    with pytest.raises(ValidationError):
        AnimationTrack(target_id="p", keyframes=[{"frame": 0}], extra=1)


def test_validate_tracks_binding_and_duplicates():
    scene = _sample_scene_with_asset()
    tr_ok = AnimationTrack(target="asset", target_id="part_a", keyframes=[{"frame": 0}, {"frame": 10}])
    tr_cam = AnimationTrack(target="camera", target_id=scene.camera.id, keyframes=[{"frame": 0}, {"frame": 10}])
    validate_tracks([tr_ok, tr_cam], scene)  # 不抛错

    with pytest.raises(RenderError) as ei:
        validate_tracks(
            [
                AnimationTrack(target="asset", target_id="part_a", keyframes=[{"frame": 0}]),
                AnimationTrack(target="asset", target_id="part_a", keyframes=[{"frame": 1}]),
            ],
            scene,
        )
    assert ei.value.code == "DUPLICATE_TRACK_TARGET"

    with pytest.raises(RenderError) as ei:
        validate_tracks(
            [AnimationTrack(target="asset", target_id="ghost", keyframes=[{"frame": 0}])], scene
        )
    assert ei.value.code == "UNKNOWN_ANIMATION_TARGET"

    with pytest.raises(RenderError) as ei:
        validate_tracks(
            [AnimationTrack(target="camera", target_id="other_cam", keyframes=[{"frame": 0}])], scene
        )
    assert ei.value.code == "UNKNOWN_ANIMATION_TARGET"


# --------------------------------------------------------------------------- #
# 3) 纯数学动画预设
# --------------------------------------------------------------------------- #
def test_turntable_animation_closure_turns_and_base_pose():
    tr = turntable_animation("part_main", 120, turns=1.0, start_frame=1)
    assert tr.target == "asset" and tr.target_id == "part_main"
    assert tr.keyframes[0].frame == 1 and tr.keyframes[-1].frame == 120
    assert len(tr.keyframes) == 5
    a0 = evaluate_track(tr, 1)
    a1 = evaluate_track(tr, 120)
    assert a0.rotation_deg == pytest.approx((0.0, 0.0, 0.0), abs=1e-12)
    assert a1.rotation_deg == pytest.approx((0.0, 0.0, 360.0), abs=1e-12)
    # 首尾闭环：末帧角 mod 360 == 首帧角
    assert (a1.rotation_deg[2] - a0.rotation_deg[2]) % 360.0 == pytest.approx(0.0, abs=1e-9)
    # 中点 180°，1/4 处 90°
    assert evaluate_track(tr, 1 + 119 / 2.0).rotation_deg[2] == pytest.approx(180.0, abs=1e-9)
    assert evaluate_track(tr, 1 + 119 / 4.0).rotation_deg[2] == pytest.approx(90.0, abs=1e-9)
    # 两圈
    tr2 = turntable_animation("part_main", 60, turns=2.0, start_frame=0)
    assert evaluate_track(tr2, 0).rotation_deg[2] == pytest.approx(0.0, abs=1e-12)
    assert evaluate_track(tr2, 59).rotation_deg[2] == pytest.approx(720.0, abs=1e-12)
    assert evaluate_track(tr2, 29.5).rotation_deg[2] == pytest.approx(360.0, abs=1e-9)
    # 基准位姿（非零位置/旋转/缩放）在整条轨道上保持不变（除 Z 角增量）
    tr3 = turntable_animation(
        "part_a", 10, turns=1.0, start_frame=3, position=(1, 2, 3), rotation_deg=(5, 6, 10), scale=(2, 2, 2)
    )
    s = evaluate_track(tr3, 3)
    assert s.position == (1.0, 2.0, 3.0) and s.scale == (2.0, 2.0, 2.0)
    assert s.rotation_deg == pytest.approx((5.0, 6.0, 10.0), abs=1e-12)
    e = evaluate_track(tr3, 12)
    assert e.rotation_deg == pytest.approx((5.0, 6.0, 370.0), abs=1e-12)
    assert e.position == (1.0, 2.0, 3.0)
    # 很少的帧数：2 帧 / 3 帧也逐帧合法
    for frames in (2, 3, 5):
        small = turntable_animation("p", frames)
        assert len(small.keyframes) == frames
        assert evaluate_track(small, frames - 1).rotation_deg[2] == pytest.approx(360.0, abs=1e-12)
    # 相机目标 kind
    cam_tr = turntable_animation("camera_main", 12, kind="camera")
    assert cam_tr.target == "camera" and cam_tr.track_id == "camera:camera_main"
    # 负例
    for bad in ("frames<2", "turns<=0", "ease"):
        with pytest.raises((RenderError, ValidationError)):
            if bad == "frames<2":
                turntable_animation("p", 1)
            elif bad == "turns<=0":
                turntable_animation("p", 10, turns=0.0)
            else:
                turntable_animation("p", 10, ease="bounce")  # type: ignore[arg-type]


def test_exploded_view_exact_displacement_and_scene_base_pose():
    scene0 = _sample_scene_with_asset()
    scene = scene0.model_copy(
        update={"assets": [*scene0.assets, SceneAsset(asset_id="part_c", source_file="part_c.glb")]}
    )
    parts = [
        ("part_a", [1, 0, 0], 0.5),
        ("part_b", [0, -2, 0]),          # 单位化后乘默认 distance=0.25
        {"asset_id": "part_c", "direction": [0, 0, 3], "distance": 0.75, "initial_position": [0.1, 0.1, 0.1]},
    ]
    tracks = exploded_view_animation(parts, 10, 50, distance=0.25, ease="linear", scene=scene)
    assert len(tracks) == 3
    assert [t.target_id for t in tracks] == ["part_a", "part_b", "part_c"]
    assert all(t.target == "asset" for t in tracks)

    # part_a：initial=(0.1,0.2,0.3)，位移=(0.5,0,0) → 末帧精确 (0.6,0.2,0.3)
    ta = tracks[0]
    assert evaluate_track(ta, 10).position == (0.1, 0.2, 0.3)
    end = evaluate_track(ta, 50).position
    assert end == pytest.approx((0.6, 0.2, 0.3), abs=1e-12)
    assert evaluate_track(ta, 10).rotation_deg == (0.0, 0.0, 15.0)
    assert evaluate_track(ta, 50).rotation_deg == (0.0, 0.0, 15.0)

    # part_b：方向 [0,-2,0] 单位化 (0,-1,0) × 0.25 → (-0.2, -0.25, 0.1)
    tb = tracks[1]
    end_b = evaluate_track(tb, 50).position
    assert end_b == pytest.approx((-0.2, -0.25, 0.1), abs=1e-12)
    assert evaluate_track(tb, 10).scale == (1.0, 1.0, 1.0)

    # part_c：方向 [0,0,3] 单位化 (0,0,1) × 0.75 → (0.1, 0.1, 0.85)
    tc = tracks[2]
    assert evaluate_track(tc, 50).position == pytest.approx((0.1, 0.1, 0.85), abs=1e-12)

    # 线性中点恰好一半位移
    mid = evaluate_track(ta, 30).position
    assert mid == pytest.approx((0.35, 0.2, 0.3), abs=1e-12)


def test_exploded_view_close_back_replay():
    tracks = exploded_view_animation(
        [("part_a", [0, 0, 1], 2.0, (1.0, 0.0, 0.0))], 0, 20, ease="linear", close_back=True
    )
    tr = tracks[0]
    assert [k.frame for k in tr.keyframes] == [0, 10, 20]
    assert evaluate_track(tr, 0).position == (1.0, 0.0, 0.0)
    assert evaluate_track(tr, 10).position == pytest.approx((1.0, 0.0, 2.0), abs=1e-12)
    assert evaluate_track(tr, 20).position == (1.0, 0.0, 0.0)  # 回放合拢
    # 中途用 ease_in_out：20 帧中第 2.5 帧 t=0.25 → 0.125 进度，第 5 帧 t=0.5 → 0.5 进度
    tr_ease = exploded_view_animation([("p", [1, 0, 0], 8.0)], 0, 20, ease="ease_in_out", close_back=True)[0]
    assert evaluate_track(tr_ease, 2.5).position[0] == pytest.approx(8.0 * 0.125, abs=1e-12)
    assert evaluate_track(tr_ease, 5).position[0] == pytest.approx(4.0, abs=1e-12)

    # 负例
    with pytest.raises(RenderError) as ei:
        exploded_view_animation([("p", [1, 0, 0])], 0, 1, close_back=True)
    assert ei.value.code == "INVALID_PARAMETER"

    with pytest.raises(RenderError) as ei:
        exploded_view_animation([("p", [0, 0, 0])], 0, 10)
    assert ei.value.code == "INVALID_ANIMATION"
    with pytest.raises(RenderError) as ei:
        exploded_view_animation([("p", [1, 0, 0]), ("p", [0, 1, 0])], 0, 10)
    assert ei.value.code == "INVALID_ANIMATION"
    with pytest.raises(RenderError) as ei:
        exploded_view_animation([], 0, 10)
    assert ei.value.code == "INVALID_ANIMATION"
    with pytest.raises(RenderError) as ei:
        exploded_view_animation([("p", [1, 0, 0])], 10, 10)
    assert ei.value.code == "INVALID_PARAMETER"
    with pytest.raises(RenderError) as ei:
        exploded_view_animation([("ghost", [1, 0, 0])], 0, 10, scene=_sample_scene_with_asset())
    assert ei.value.code == "UNKNOWN_ANIMATION_TARGET"
    with pytest.raises(RenderError) as ei:
        exploded_view_animation([("p", [1, 0, 0])], 0, 10, distance=-1.0)
    assert ei.value.code == "INVALID_PARAMETER"


def _euler_matrix(rot_deg):
    """测试内独立实现的 R = Rz·Ry·Rx（不调用被测模块的矩阵函数）。"""
    x, y, z = (math.radians(a) for a in rot_deg)
    cx, sx = math.cos(x), math.sin(x)
    cy, sy = math.cos(y), math.sin(y)
    cz, sz = math.cos(z), math.sin(z)
    return (
        (cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx),
        (sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx),
        (-sy, cy * sx, cy * cx),
    )


def test_camera_orbit_constant_radius_and_look_at():
    target = (0.3, -0.2, 0.5)
    radius = 3.0
    elevation = 25.0
    frames = 72
    tr = camera_orbit_animation(target, radius, elevation, frames, camera_id="camera_main", start_frame=1, turns=1.0)
    assert tr.target == "camera" and tr.target_id == "camera_main"
    assert len(tr.keyframes) == frames
    assert [k.frame for k in tr.keyframes] == list(range(1, 73))

    max_dist_err = 0.0
    min_dot = 1.0
    min_up_z = 1.0
    expected_z = target[2] + radius * math.sin(math.radians(elevation))
    for f in range(1, frames + 1):
        s = evaluate_track(tr, f)
        dist = math.dist(s.position, target)
        max_dist_err = max(max_dist_err, abs(dist - radius))
        assert s.position[2] == pytest.approx(expected_z, abs=1e-9)
        R = _euler_matrix(s.rotation_deg)
        # 相机局部 -Z（第三列取负）应指向 target
        fwd = (-R[0][2], -R[1][2], -R[2][2])
        want = tuple((target[i] - s.position[i]) / dist for i in range(3))
        dot = sum(fwd[i] * want[i] for i in range(3))
        min_dot = min(min_dot, dot)
        # 局部 +Y（第二列）应朝上（世界 Z 分量为正）
        min_up_z = min(min_up_z, R[2][1])
    assert max_dist_err <= 1e-6
    assert max_dist_err < 1e-12
    assert min_dot > 0.999999
    assert min_up_z > 0.5

    # 首尾闭环（turns=1）：首帧与末帧位置/朝向一致
    first = evaluate_track(tr, 1)
    last = evaluate_track(tr, frames)
    assert math.dist(first.position, last.position) < 1e-9
    assert first.rotation_deg == pytest.approx(last.rotation_deg, abs=1e-6)

    # 方位角解析验证：i=0 在 start_azimuth 方向，i=frames-1 转满一圈
    p0 = evaluate_track(tr, 1).position
    want0 = (
        target[0] + radius * math.cos(math.radians(elevation)),
        target[1],
        expected_z,
    )
    assert p0 == pytest.approx(want0, abs=1e-9)

    # 负仰角 + 1/4 圈 + 自定义起始方位
    tr_q = camera_orbit_animation(
        (0, 0, 0), 2.0, -10.0, 5, start_frame=0, turns=0.25, start_azimuth_deg=0.0
    )
    pe = evaluate_track(tr_q, 4).position
    # 末帧方位角 90° → (0, r cosφ, r sinφ)
    phi = math.radians(-10.0)
    assert pe == pytest.approx((0.0, 2.0 * math.cos(phi), 2.0 * math.sin(phi)), abs=1e-9)
    for f in range(0, 5):
        assert abs(math.dist(evaluate_track(tr_q, f).position, (0.0, 0.0, 0.0)) - 2.0) <= 1e-6

    # 负例
    for args, code in (
        (((0, 0, 0), 0.0, 20.0, 10), "INVALID_PARAMETER"),
        (((0, 0, 0), -1.0, 20.0, 10), "INVALID_PARAMETER"),
        (((0, 0, 0), 2.0, 89.5, 10), "INVALID_PARAMETER"),
        (((0, 0, 0), 2.0, -90.0, 10), "INVALID_PARAMETER"),
        (((0, 0, 0), 2.0, 20.0, 1), "INVALID_PARAMETER"),
    ):
        with pytest.raises(RenderError) as ei:
            camera_orbit_animation(*args)
        assert ei.value.code == code
    with pytest.raises(RenderError):
        look_at_euler_xyz_deg((0, 0, 0), (0, 0, 0))


def test_summarize_tracks():
    scene = _sample_scene_with_asset()
    tr = turntable_animation("part_a", 100, start_frame=1)
    summary = summarize_tracks([tr], max_samples=5)
    assert len(summary) == 1
    item = summary[0]
    assert item["track_id"] == "asset:part_a" and item["target"] == "asset"
    assert item["keyframe_count"] == 5
    assert item["frame_start"] == 1 and item["frame_end"] == 100
    assert len(item["samples"]) == 5 and item["samples"][0]["frame"] == 1 and item["samples"][-1]["frame"] == 100
    assert item["samples"][2]["frame"] in (49, 50, 51)
    json.dumps(summary)  # 可序列化
    # 帧范围小：全部帧都采
    small = summarize_tracks([AnimationTrack(target_id="part_a", keyframes=[{"frame": 0}, {"frame": 3}])], 5)
    assert [s["frame"] for s in small[0]["samples"]] == [0, 1, 2, 3]
    # 单帧轨道
    single = summarize_tracks([AnimationTrack(target_id="part_a", keyframes=[{"frame": 7}])], 5)
    assert [s["frame"] for s in single[0]["samples"]] == [7]
    with pytest.raises(RenderError):
        summarize_tracks([], max_samples=1)
    # 校验经过场景的绑定
    validate_tracks([tr], scene)


# --------------------------------------------------------------------------- #
# 4) Blender 运行时诚实探测
# --------------------------------------------------------------------------- #
def test_probe_current_environment_is_honest():
    status = probe_blender()
    # 本测试环境没有安装 blender：必须诚实返回不可用，绝不假装
    assert status.available is False
    assert status.executable is None
    assert status.version is None
    assert status.reasons == [REASON_NOT_FOUND]
    assert status.minimum_supported_version == MINIMUM_SUPPORTED_VERSION
    d = status.to_dict()
    assert d["available"] is False and d["reasons"] == [REASON_NOT_FOUND]
    assert "不生成任何图像" in d["honesty_note"] or "不会假装" in d["honesty_note"]
    assert status.version_tuple is None


def test_probe_mock_installed_and_version_too_old():
    fake = "".join([chr(47), "opt", chr(47), "blender", chr(47), "blender"])
    ok = probe_blender(
        which=lambda name: fake if name == "blender" else None,
        version_runner=lambda exe: subprocess.CompletedProcess(
            [exe, "--version"], 0, "Blender 4.2.1\n\tbuild date: 2024-01-01\n", ""
        ),
    )
    assert ok.available is True
    assert ok.executable == fake
    assert ok.version == "4.2.1"
    assert ok.version_tuple == (4, 2, 1)
    assert ok.reasons == []

    old = probe_blender(
        which=lambda name: fake,
        version_runner=lambda exe: subprocess.CompletedProcess([exe, "--version"], 0, "Blender 3.6.5\n", ""),
    )
    assert old.available is False
    assert old.executable == fake
    assert old.version == "3.6.5"
    assert old.reasons == [REASON_VERSION_TOO_OLD]
    assert old.version_tuple == (3, 6, 5)


def test_probe_mock_corrupt_output_timeout_and_nonzero_exit():
    fake = "blender"
    corrupt = probe_blender(which=lambda _: fake, version_runner=lambda exe: "not a version string")
    assert corrupt.available is False
    assert corrupt.version is None
    assert corrupt.reasons == [REASON_VERSION_UNPARSEABLE]
    assert corrupt.executable == fake

    def boom(exe):
        raise subprocess.TimeoutExpired(cmd=[exe, "--version"], timeout=10)

    timed_out = probe_blender(which=lambda _: fake, version_runner=boom)
    assert timed_out.available is False
    assert timed_out.reasons == [REASON_PROBE_FAILED]
    assert timed_out.version is None

    failed = probe_blender(
        which=lambda _: fake,
        version_runner=lambda exe: subprocess.CompletedProcess([exe, "--version"], 1, "", "error"),
    )
    assert failed.available is False
    assert failed.reasons == [REASON_PROBE_FAILED]

    none_result = probe_blender(which=lambda _: fake, version_runner=lambda exe: None)
    assert none_result.available is False and none_result.reasons == [REASON_PROBE_FAILED]

    # 字符串直接返回也支持
    as_str = probe_blender(which=lambda _: fake, version_runner=lambda exe: "Blender 5.0.0\n")
    assert as_str.available is True and as_str.version == "5.0.0"


def test_probe_common_system_paths_discovery_and_version_parse():
    # 不在 PATH，但常见路径存在（DI：不触碰真实文件系统）
    linux_path = "/usr/bin/blender"
    seen = probe_blender(
        which=lambda _: None,
        exists_fn=lambda p: p == linux_path,
        version_runner=lambda exe: "Blender 4.3.2\nBuild hash abcdef\n",
        platform_system="linux",
    )
    assert seen.available is True and seen.executable == linux_path and seen.version == "4.3.2"

    darwin = common_blender_candidates("darwin", {})
    assert "/Applications/Blender.app/Contents/MacOS/Blender" in darwin
    linux = common_blender_candidates("linux", {})
    assert "/usr/bin/blender" in linux and "/usr/local/bin/blender" in linux
    win = common_blender_candidates("win32", {"ProgramFiles": "/fake/prog files"})
    assert isinstance(win, list)

    # extra_candidates 回退
    extra = probe_blender(
        which=lambda _: None,
        exists_fn=lambda p: p == "/custom/blender",
        version_runner=lambda exe: "Blender 4.2",
        platform_system="linux",
        extra_candidates=["/custom/blender"],
    )
    assert extra.available is True and extra.version == "4.2" and extra.version_tuple == (4, 2, 0)

    # 全都不存在 → blender_not_found
    missing = probe_blender(
        which=lambda _: None, exists_fn=lambda p: False, platform_system="linux", env={}
    )
    assert missing.available is False and missing.reasons == [REASON_NOT_FOUND] and missing.executable is None

    assert parse_blender_version("Blender 4.2.1\nBuild 123") == ("4.2.1", (4, 2, 1))
    assert parse_blender_version("Blender 4.2") == ("4.2", (4, 2, 0))
    assert parse_blender_version("garbage") is None
    assert parse_blender_version(None) is None
    assert parse_blender_version("") is None


# --------------------------------------------------------------------------- #
# 5) Blender 脚本生成
# --------------------------------------------------------------------------- #
def test_generate_blender_script_ast_parse_both_modes_and_deterministic():
    scene = _sample_scene_with_asset()
    tracks = [
        turntable_animation("part_a", 120, start_frame=1),
        camera_orbit_animation(scene.camera.target, 2.5, 20.0, 60, start_frame=1),
    ]
    for mode in ("preview", "render"):
        script = generate_blender_script(scene, tracks, mode=mode)
        ast.parse(script)  # 必须通过语法校验
        assert f'MODE = "{mode}"' in script
        assert script == generate_blender_script(scene, tracks, mode=mode)
        assert script.startswith("#!/usr/bin/env python3")


def test_generate_blender_script_contains_required_bpy_constructs():
    scene = _sample_scene_with_asset()
    tracks = [exploded_view_animation([("part_a", [1, 0, 0], 0.5), ("part_b", [0, 1, 0], 0.5)], 1, 60)[0]]
    script = generate_blender_script(scene, tracks, mode="render")
    ast.parse(script)
    required = [
        "import bpy",
        "from mathutils import Vector",
        "read_factory_settings(use_empty=True)",
        "bpy.ops.import_scene.gltf(filepath=path)",
        "bpy.ops.wm.stl_import(filepath=path)",
        "cannot natively import STEP",
        "bpy.data.cameras.new",
        "bpy.data.lights.new",
        "Principled BSDF",
        "Base Color",
        "Metallic",
        "Roughness",
        "keyframe_insert",
        "scene.render.engine",
        "BLENDER_EEVEE_NEXT",
        "scene.cycles.samples",
        "scene.render.resolution_x",
        "scene.render.fps",
        "scene.frame_start",
        "scene.frame_end",
        "bpy.ops.render.render",
        "to_track_quat",
        "blender --background --python render_scene.py",
        "本系统未冒充渲染结果",
        "steel_304",
        "pla_matte",
        "focal_length_mm",
        "ortho_scale",
        "spot_size",
    ]
    for token in required:
        assert token in script, f"missing token {token!r}"
    # 诚实声明与配置值确实写入
    assert HONESTY_NOTE_SCRIPT in script
    assert "'energy': 320.0" in script
    assert "'resolution_x': 1280" in script
    assert "'frame_end': 120" in script
    assert "'focal_length_mm': 50.0" in script
    # 预览模式采样数封顶 16，写入 SCENE_CONFIG
    preview = generate_blender_script(scene, tracks, mode="preview")
    assert "'preview_samples': 16" in preview
    assert "'samples': 64" in preview
    # 预览只渲染单帧（frame_end = frame_start）
    assert 'int(cfg["frame_start"]) if mode == "preview" else int(cfg["frame_end"])' in preview
    # 确定性：同一输入相同输出
    assert script == generate_blender_script(scene, tracks, mode="render")


def test_generate_blender_script_no_local_paths_or_secrets():
    scene = _sample_scene_with_asset()
    tracks = [turntable_animation("part_a", 24, start_frame=1)]
    script = generate_blender_script(scene, tracks, mode="render")
    assert scan_text_for_leaks(script) == []
    for token in _FORBIDDEN_PATH_TOKENS:
        assert token not in script
    # 资产路径只在脚本里以文件名的形式出现
    assert "part_a.glb" in script and "part_b.stl" in script
    assert "assets" in script


def test_generate_blender_script_rejects_bad_inputs():
    scene = _sample_scene_with_asset()
    with pytest.raises(RenderError) as ei:
        generate_blender_script(scene, [], mode="cinema")
    assert ei.value.code == "INVALID_MODE"
    with pytest.raises(RenderError) as ei:
        generate_blender_script("not a scene", [], mode="preview")  # type: ignore[arg-type]
    assert ei.value.code == "INVALID_SCENE"
    bad_track = AnimationTrack(target="asset", target_id="ghost", keyframes=[{"frame": 0}])
    with pytest.raises(RenderError) as ei:
        generate_blender_script(scene, [bad_track], mode="preview")
    assert ei.value.code == "UNKNOWN_ANIMATION_TARGET"
    dup = [
        AnimationTrack(target="asset", target_id="part_a", keyframes=[{"frame": 0}]),
        AnimationTrack(target="asset", target_id="part_a", keyframes=[{"frame": 1}]),
    ]
    with pytest.raises(RenderError) as ei:
        generate_blender_script(scene, dup, mode="preview")
    assert ei.value.code == "DUPLICATE_TRACK_TARGET"


# --------------------------------------------------------------------------- #
# 6) 导出包（确定性 zip / 安全净化 / GLB 嵌入）
# --------------------------------------------------------------------------- #
def test_bundle_deterministic_bytes_structure_and_manifest():
    scene = _sample_scene_with_asset()
    tracks = [exploded_view_animation([("part_a", [1, 0, 0], 0.5), ("part_b", [0, 1, 0], 0.5)], 1, 60)[0]]
    b1 = export_blender_bundle_bytes(scene, tracks, mode="render")
    b2 = export_blender_bundle_bytes(scene, tracks, mode="render")
    assert b1 == b2  # 字节级确定性
    assert hashlib.sha256(b1).hexdigest() == hashlib.sha256(b2).hexdigest()

    zf = zipfile.ZipFile(io.BytesIO(b1))
    assert zf.namelist() == [ZIP_MANIFEST_NAME, ZIP_SCRIPT_NAME, ZIP_README_NAME]
    for info in zf.infolist():
        assert info.date_time == (1980, 1, 1, 0, 0, 0)
    script_text = zf.read(ZIP_SCRIPT_NAME).decode("utf-8")
    ast.parse(script_text)
    readme = zf.read(ZIP_README_NAME).decode("utf-8")

    manifest = json.loads(zf.read(ZIP_MANIFEST_NAME).decode("utf-8"))
    assert manifest["manifest_version"] == BUNDLE_MANIFEST_VERSION
    assert manifest["mode"] == "render"
    assert manifest["dry_run"] is True
    assert manifest["executed"] is False
    assert manifest["has_rendered_output"] is False
    assert manifest["honesty_note"] == HONESTY_NOTE_BUNDLE
    assert manifest["scene"]["scene_id"] == scene.scene_id
    assert manifest["scene"]["assets"][0]["source_file"] == "part_a.glb"
    assert manifest["animation_tracks"][0]["target_id"] == "part_a"
    assert len(manifest["animation_tracks"][0]["keyframes"]) == 2
    assert sorted(manifest["material_presets"]) == ["pla_matte", "steel_304"]
    assert manifest["material_presets"]["steel_304"]["metallic"] == 1.0
    # 校验摘要与文件内容一致
    ck = manifest["checksums"]
    assert ck["script_sha256"] == hashlib.sha256(script_text.encode("utf-8")).hexdigest()
    assert ck["readme_sha256"] == hashlib.sha256(readme.encode("utf-8")).hexdigest()
    assert manifest["files"][ZIP_SCRIPT_NAME]["sha256"] == ck["script_sha256"]
    assert manifest["files"][ZIP_README_NAME]["bytes"] == len(readme.encode("utf-8"))
    assert len(manifest["sampled_summary"]) == 1
    # 未嵌入资产时 embedded=false
    assert all(a["embedded"] is False and a["bytes"] is None for a in manifest["assets"])
    assert manifest["embedded_asset_files"] == []
    # README 内容
    assert "blender --background --python render_scene.py" in readme
    assert "本系统未冒充渲染结果" in readme
    assert "PNG/EXR/MP4" in readme and ".step" in readme
    assert ".glb" in readme
    assert scan_text_for_leaks(readme) == []
    assert scan_text_for_leaks(script_text) == []
    assert scan_text_for_leaks(zf.read(ZIP_MANIFEST_NAME).decode("utf-8")) == []

    # 预览模式 manifest 记录 mode=preview
    bp = export_blender_bundle_bytes(scene, tracks, mode="preview")
    mp = json.loads(zipfile.ZipFile(io.BytesIO(bp)).read(ZIP_MANIFEST_NAME))
    assert mp["mode"] == "preview"
    assert b'@"@"' not in bp and b"@@" not in script_text.encode("utf-8")

    # 输入错误模式
    with pytest.raises(RenderError) as ei:
        export_blender_bundle_bytes(scene, tracks, mode="x")
    assert ei.value.code == "INVALID_MODE"


def test_bundle_embeds_real_glb_bytes():
    glb = _tiny_glb_bytes()
    scene = make_studio_scene("cube10.glb", material="aluminum_6061")
    tracks = [turntable_animation("part_main", 24, start_frame=1)]
    bundle = export_blender_bundle_bytes(scene, tracks, asset_files={"cube10.glb": glb}, mode="render")
    zf = zipfile.ZipFile(io.BytesIO(bundle))
    assert zf.namelist() == [ZIP_MANIFEST_NAME, ZIP_SCRIPT_NAME, ZIP_README_NAME, ZIP_ASSETS_PREFIX + "cube10.glb"]
    assert zf.read(ZIP_ASSETS_PREFIX + "cube10.glb") == glb
    manifest = json.loads(zf.read(ZIP_MANIFEST_NAME))
    a = manifest["assets"][0]
    assert a["embedded"] is True and a["bytes"] == len(glb)
    assert a["sha256"] == hashlib.sha256(glb).hexdigest()
    assert manifest["embedded_asset_files"] == [
        {
            "name": "cube10.glb",
            "path": ZIP_ASSETS_PREFIX + "cube10.glb",
            "bytes": len(glb),
            "sha256": hashlib.sha256(glb).hexdigest(),
        }
    ]
    readme = zf.read(ZIP_README_NAME).decode("utf-8")
    assert "assets/cube10.glb" in readme
    # 确定性仍然成立
    again = export_blender_bundle_bytes(scene, tracks, asset_files=[("cube10.glb", glb)], mode="render")
    assert again == bundle
    # 资产列表顺序影响输出顺序（按名字排序）
    scene2 = make_studio_scene("z.glb")
    b = export_blender_bundle_bytes(
        scene2, None, asset_files=[("z.glb", b"zzz"), ("a.stl", b"aaa")], mode="preview"
    )
    zf2 = zipfile.ZipFile(io.BytesIO(b))
    assert zf2.namelist()[3:] == ["assets/a.stl", "assets/z.glb"]


def test_bundle_asset_file_sanitization_fail_closed():
    scene = make_studio_scene("p.glb")
    bad_names = [
        "../evil.glb",
        "/" + "tmp" + "/evil.glb",
        "dir/evil.glb",
        "dir" + chr(92) + "evil.glb",
        "C" + ":/evil.glb",
        "evil\x00.glb",
        "evil\x1f.glb",
        "evil.glb ",
        "evil.txt",
        "evil",
        "",
    ]
    for name in bad_names:
        with pytest.raises(RenderError) as ei:
            export_blender_bundle_bytes(scene, None, asset_files={name: b"x"}, mode="preview")
        assert ei.value.code in ("UNSAFE_ASSET_NAME", "UNSUPPORTED_ASSET_FORMAT", "INVALID_ASSET_NAME"), name

    with pytest.raises(RenderError) as ei:
        export_blender_bundle_bytes(scene, None, asset_files={"p.glb": "not bytes"}, mode="preview")  # type: ignore[dict-item]
    assert ei.value.code == "INVALID_ASSET_BYTES"

    with pytest.raises(RenderError) as ei:
        export_blender_bundle_bytes(scene, None, asset_files=[("p.glb", b"a"), ("p.glb", b"b")], mode="preview")
    assert ei.value.code == "DUPLICATE_ASSET_FILE"

    many = [(f"f{i}.glb", b"x") for i in range(17)]
    with pytest.raises(RenderError) as ei:
        export_blender_bundle_bytes(scene, None, asset_files=many, mode="preview")
    assert ei.value.code == "TOO_MANY_ASSETS"

    # 单文件超限（32 MiB + 1）→ ASSET_TOO_LARGE
    with pytest.raises(RenderError) as ei:
        export_blender_bundle_bytes(
            scene, None, asset_files={"big.glb": b"\x00" * (32 * 1024 * 1024 + 1)}, mode="preview"
        )
    assert ei.value.code == "ASSET_TOO_LARGE"


def test_scan_text_for_leaks_detects_paths_and_secrets():
    assert scan_text_for_leaks("hello world, blender --background --python render_scene.py") == []
    assert scan_text_for_leaks("path = " + "/" + "work" + "space" + "/repo/x") == ["local_path_token"]
    assert scan_text_for_leaks("see " + "." + "scratch" + "/x") == ["local_path_token"]
    assert scan_text_for_leaks("home at " + "/" + "Us" + "ers/" + "bob") == ["local_path_token"]
    assert scan_text_for_leaks("win " + "C" + ":" + chr(92) + "part.glb") == ["windows_drive_path"]
    secret = "s" + "k" + "-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    assert scan_text_for_leaks("key=" + secret) == ["secret_pattern:secret_key_prefix"]
    assert scan_text_for_leaks("gh" + "p_" + "A" * 30) == ["secret_pattern:github_token"]
    assert scan_text_for_leaks("AK" + "IA" + "ABCDEFGHIJKLMNOP") == ["secret_pattern:aws_access_key"]
    assert scan_text_for_leaks("-----BEGIN RSA " + "PRIVATE KEY-----") == ["secret_pattern:private_key_block"]
    assert scan_text_for_leaks("password = " + "A" * 20) == ["secret_pattern:assigned_secret"]
    assert scan_text_for_leaks(123) == ["not_text"]  # type: ignore[arg-type]


def test_bundle_fail_closed_when_scene_carries_leaky_text():
    # 用 model_copy(update=...) 绕过 pydantic 校验，模拟脏数据试图泄露进包（fail-closed 必须拦截）
    scene = make_studio_scene("p.glb")
    leaky_path = scene.model_copy(update={"scene_id": "/" + "work" + "space" + "/leak"})
    with pytest.raises(RenderError) as ei:
        export_blender_bundle_bytes(leaky_path, None, mode="preview")
    assert ei.value.code == "UNSAFE_BUNDLE_CONTENT"
    assert ei.value.details["issues"] == ["local_path_token"]
    assert ei.value.details["entry"] == ZIP_MANIFEST_NAME

    leaky_secret = scene.model_copy(update={"scene_id": "s" + "k" + "-" + "A1b2C3d4E5f6G7h8I9j0K1l2"})
    with pytest.raises(RenderError) as ei2:
        export_blender_bundle_bytes(leaky_secret, None, mode="preview")
    assert ei2.value.code == "UNSAFE_BUNDLE_CONTENT"
    assert ei2.value.details["issues"] == ["secret_pattern:secret_key_prefix"]


# --------------------------------------------------------------------------- #
# 7) HTTP API
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def api_client(tmp_path_factory):
    root = tmp_path_factory.mktemp("ais-render-api")
    settings = load_settings(root=root, env={})
    settings.data_dir = root / "data"
    app = create_app(settings=settings)
    return TestClient(app)


def test_api_status_reports_honest_probe_and_execution_disabled(api_client, monkeypatch):
    monkeypatch.delenv(RENDER_EXECUTION_ENV, raising=False)
    r = api_client.get("/api/v2/render/status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["module"] == API_MODULE_NAME
    assert body["blender"]["available"] is False
    assert body["blender"]["executable"] is None and body["blender"]["version"] is None
    assert body["blender"]["reasons"] == [REASON_NOT_FOUND]
    assert body["blender"]["minimum_supported_version"] == MINIMUM_SUPPORTED_VERSION
    assert body["execution_enabled"] is False
    assert body["execution_switch_enabled"] is False
    assert body["execution_switch_env"] == RENDER_EXECUTION_ENV
    assert body["has_rendered_output"] is False
    assert "honesty_note" in body and body["honesty_note"]


def test_api_plan_studio_dry_run_and_download(api_client):
    r = api_client.post("/api/v2/render/plan", json={"preset": "studio", "source_file": "part.glb"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["dry_run"] is True and body["executed"] is False
    assert body["has_rendered_output"] is False
    assert body["mode"] == "preview"
    assert body["scene"]["scene_id"] == "studio_scene"
    assert body["scene"]["assets"][0]["source_file"] == "part.glb"
    assert body["animation_tracks"] == []
    assert body["sampling_summary"] == []
    ast.parse(body["script"])
    assert hashlib.sha256(body["script"].encode("utf-8")).hexdigest() == body["script_sha256"]
    assert body["blender"]["available"] is False
    assert "未执行 Blender" in body["honesty_note"]

    # 直接给 scene 对象 + render 模式
    scene = make_studio_scene("part.glb", frame_end=48)
    r2 = api_client.post("/api/v2/render/plan", json={"scene": scene.model_dump(mode="json"), "mode": "render"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["mode"] == "render"
    ast.parse(r2.json()["script"])

    # ?download=1 返回脚本附件
    rd = api_client.post(
        "/api/v2/render/plan", params={"download": 1}, json={"preset": "studio", "source_file": "part.glb"}
    )
    assert rd.status_code == 200
    assert rd.headers["content-type"].startswith("text/plain")
    assert rd.headers["x-ais-render-executed"] == "false"
    assert "render_scene.py" in rd.headers["content-disposition"]
    ast.parse(rd.text)


def test_api_plan_animation_presets_and_sampling_summary(api_client):
    # 转台：turntable 预设 + turntable 动画
    r = api_client.post(
        "/api/v2/render/plan",
        json={
            "preset": "turntable",
            "source_file": "rotor.glb",
            "frames": 60,
            "material": "steel_304",
            "animation": {"type": "turntable", "turns": 1.0},
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scene"]["render"]["frame_end"] == 60
    assert body["scene"]["assets"][0]["material"] == "steel_304"
    assert len(body["animation_tracks"]) == 1
    tr = body["animation_tracks"][0]
    assert tr["track_id"] == "asset:part_main" and tr["target"] == "asset"
    assert tr["keyframes"][0]["frame"] == 1 and tr["keyframes"][-1]["frame"] == 60
    assert tr["keyframes"][-1]["rotation_deg"][2] == pytest.approx(360.0, abs=1e-9)
    summ = body["sampling_summary"][0]
    assert summ["frame_start"] == 1 and summ["frame_end"] == 60
    assert len(summ["samples"]) == 5
    assert summ["samples"][-1]["rotation_deg"][2] == pytest.approx(360.0, abs=1e-9)
    ast.parse(body["script"])

    # 爆炸图：给出 scene（两资产）+ exploded_view（close_back）
    scene = _sample_scene_with_asset()
    r2 = api_client.post(
        "/api/v2/render/plan",
        json={
            "scene": scene.model_dump(mode="json"),
            "mode": "render",
            "animation": {
                "type": "exploded_view",
                "start_frame": 1,
                "end_frame": 61,
                "distance": 0.4,
                "close_back": True,
                "parts": [{"asset_id": "part_a", "direction": [1, 0, 0]}, {"asset_id": "part_b", "direction": [0, 0, 1]}],
            },
        },
    )
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert [t["target_id"] for t in b2["animation_tracks"]] == ["part_a", "part_b"]
    assert len(b2["sampling_summary"]) == 2
    assert b2["sampling_summary"][0]["samples"][0]["position"] == pytest.approx([0.1, 0.2, 0.3], abs=1e-9)
    mid = b2["sampling_summary"][0]["samples"][2]  # 5 点采样的正中间 = start(1)+30 = 31
    assert mid["frame"] == 31
    assert mid["position"][0] == pytest.approx(0.5, abs=1e-9)
    assert b2["sampling_summary"][0]["samples"][-1]["position"] == pytest.approx([0.1, 0.2, 0.3], abs=1e-9)

    # 环绕运镜
    r3 = api_client.post(
        "/api/v2/render/plan",
        json={
            "preset": "studio",
            "source_file": "part.glb",
            "animation": {
                "type": "camera_orbit",
                "target": [0.0, 0.0, 0.35],
                "radius": 3.0,
                "elevation_deg": 20.0,
                "frames": 36,
                "start_frame": 1,
                "turns": 1.0,
            },
        },
    )
    assert r3.status_code == 200, r3.text
    b3 = r3.json()
    tr3 = b3["animation_tracks"][0]
    assert tr3["target"] == "camera" and tr3["target_id"] == "camera_main"
    assert len(tr3["keyframes"]) == 36
    for sample in b3["sampling_summary"][0]["samples"]:
        pos = sample["position"]
        assert math.dist(pos, (0.0, 0.0, 0.35)) == pytest.approx(3.0, abs=1e-6)
    ast.parse(b3["script"])

    # animation type none
    r4 = api_client.post(
        "/api/v2/render/plan",
        json={"preset": "studio", "source_file": "part.glb", "animation": {"type": "none"}},
    )
    assert r4.status_code == 200 and r4.json()["animation_tracks"] == []


def test_api_plan_validation_errors(api_client):
    # 退化相机 → 422 INVALID_SCENE + issues
    r = api_client.post(
        "/api/v2/render/plan",
        json={"scene": {"camera": {"position": [0, 0, 0], "target": [0, 0, 0]}}},
    )
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "INVALID_SCENE" and err["issues"][0]["type"] == "camera_degenerate"
    assert r.json()["executed"] is False and r.json()["dry_run"] is True

    # 缺场景来源
    r = api_client.post("/api/v2/render/plan", json={})
    assert r.status_code == 422 and r.json()["error"]["code"] == "MISSING_SCENE"
    # scene 与 preset 同时给出
    r = api_client.post("/api/v2/render/plan", json={"preset": "studio", "scene": make_studio_scene("a.glb").model_dump(mode="json")})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_REQUEST"
    # 未知 preset
    r = api_client.post("/api/v2/render/plan", json={"preset": "hollywood", "source_file": "a.glb"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PRESET"
    # 非法资产文件名（preset 场景）
    r = api_client.post("/api/v2/render/plan", json={"preset": "studio", "source_file": "../evil.glb"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_SCENE"
    # 未知动画类型
    r = api_client.post(
        "/api/v2/render/plan",
        json={"preset": "studio", "source_file": "a.glb", "animation": {"type": "dance"}},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_ANIMATION"
    # 动画绑定不存在的资产
    r = api_client.post(
        "/api/v2/render/plan",
        json={
            "preset": "turntable",
            "source_file": "a.glb",
            "frames": 30,
            "animation": {"type": "turntable", "target_id": "ghost"},
        },
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNKNOWN_ANIMATION_TARGET"
    # 非法 mode
    r = api_client.post("/api/v2/render/plan", json={"preset": "studio", "source_file": "a.glb", "mode": "final"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_MODE"
    # 请求体多余字段（pydantic 422）
    r = api_client.post("/api/v2/render/plan", json={"preset": "studio", "source_file": "a.glb", "bogus": 1})
    assert r.status_code == 422


def test_api_export_bundle_zip_headers_and_embedded_glb(api_client):
    glb = _tiny_glb_bytes()
    r = api_client.post(
        "/api/v2/render/export-bundle",
        json={
            "preset": "studio",
            "source_file": "cube10.glb",
            "mode": "render",
            "assets_b64": {"cube10.glb": base64.b64encode(glb).decode("ascii")},
        },
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/zip")
    assert r.headers["x-ais-render-dry-run"] == "true"
    assert r.headers["x-ais-render-executed"] == "false"
    assert r.headers["x-ais-render-has-output"] == "false"
    assert r.headers["x-ais-render-mode"] == "render"
    assert r.headers["x-ais-render-bundle-bytes"] == str(len(r.content))
    assert r.headers["x-ais-render-bundle-sha256"] == hashlib.sha256(r.content).hexdigest()
    assert "scene_manifest.json" in r.headers["x-ais-render-bundle-entries"]
    assert "render_scene.py" in r.headers["x-ais-render-bundle-entries"]
    assert "studio_scene" in r.headers["content-disposition"] and ".zip" in r.headers["content-disposition"]

    zf = zipfile.ZipFile(io.BytesIO(r.content))
    assert zf.namelist() == [
        ZIP_MANIFEST_NAME,
        ZIP_SCRIPT_NAME,
        ZIP_README_NAME,
        ZIP_ASSETS_PREFIX + "cube10.glb",
    ]
    assert zf.read(ZIP_ASSETS_PREFIX + "cube10.glb") == glb
    ast.parse(zf.read(ZIP_SCRIPT_NAME).decode("utf-8"))
    manifest = json.loads(zf.read(ZIP_MANIFEST_NAME))
    assert manifest["mode"] == "render" and manifest["executed"] is False
    assert manifest["assets"][0]["embedded"] is True
    assert manifest["assets"][0]["sha256"] == hashlib.sha256(glb).hexdigest()

    # 相同请求 → 字节级确定性
    r_again = api_client.post(
        "/api/v2/render/export-bundle",
        json={
            "preset": "studio",
            "source_file": "cube10.glb",
            "mode": "render",
            "assets_b64": {"cube10.glb": base64.b64encode(glb).decode("ascii")},
        },
    )
    assert r_again.content == r.content

    # 不带资产：纯脚本包，默认 mode=render
    r2 = api_client.post("/api/v2/render/export-bundle", json={"preset": "turntable", "source_file": "rotor.glb", "frames": 30})
    assert r2.status_code == 200
    zf2 = zipfile.ZipFile(io.BytesIO(r2.content))
    assert zf2.namelist() == [ZIP_MANIFEST_NAME, ZIP_SCRIPT_NAME, ZIP_README_NAME]
    assert json.loads(zf2.read(ZIP_MANIFEST_NAME))["mode"] == "render"


def test_api_export_bundle_fail_closed_assets_and_errors(api_client):
    base = {"preset": "studio", "source_file": "part.glb"}
    # 路径穿越文件名 → 400 UNSAFE_ASSET_NAME（解码前就拒绝）
    r = api_client.post(
        "/api/v2/render/export-bundle",
        json={**base, "assets_b64": {"../evil.glb": base64.b64encode(b"x").decode()}},
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "UNSAFE_ASSET_NAME"
    r = api_client.post(
        "/api/v2/render/export-bundle",
        json={**base, "assets_b64": {"a" + chr(92) + "b.glb": base64.b64encode(b"x").decode()}},
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "UNSAFE_ASSET_NAME"
    # 非白名单后缀
    r = api_client.post(
        "/api/v2/render/export-bundle",
        json={**base, "assets_b64": {"evil.exe": base64.b64encode(b"MZ").decode()}},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNSUPPORTED_ASSET_FORMAT"
    # 非法 base64
    r = api_client.post("/api/v2/render/export-bundle", json={**base, "assets_b64": {"part.glb": "!!!not base64!!!"}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_ASSET_BYTES"
    # 场景校验失败
    r = api_client.post("/api/v2/render/export-bundle", json={"scene": {"camera": {"position": [0, 0, 0], "target": [0, 0, 0]}}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_SCENE"
    # 未知 preset
    r = api_client.post("/api/v2/render/export-bundle", json={"preset": "nope"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PRESET"


def test_api_execute_default_403_and_switch_on_503_and_mock_501(api_client, monkeypatch, tmp_path):
    monkeypatch.delenv(RENDER_EXECUTION_ENV, raising=False)
    r = api_client.post("/api/v2/render/execute", json={"preset": "studio", "source_file": "part.glb"})
    assert r.status_code == 403, r.text
    body = r.json()
    assert body["ok"] is False and body["executed"] is False and body["has_rendered_output"] is False
    assert body["error"]["code"] == "RENDER_DISABLED"
    assert "render_execution_disabled" in body["error"]["reasons"]
    assert body["error"]["blender"]["available"] is False
    assert "executed" not in body or body["executed"] is False

    # 无请求体也能 fail-closed 403
    r_empty = api_client.post("/api/v2/render/execute")
    assert r_empty.status_code == 403 and r_empty.json()["error"]["code"] == "RENDER_DISABLED"

    # 打开环境变量开关 → 本机无 Blender → 503 BLENDER_UNAVAILABLE
    monkeypatch.setenv(RENDER_EXECUTION_ENV, "1")
    r2 = api_client.post("/api/v2/render/execute", json={"preset": "studio", "source_file": "part.glb"})
    assert r2.status_code == 503, r2.text
    b2 = r2.json()
    assert b2["ok"] is False and b2["executed"] is False and b2["has_rendered_output"] is False
    assert b2["error"]["code"] == "BLENDER_UNAVAILABLE"
    assert REASON_NOT_FOUND in b2["error"]["reasons"] or "blender_unavailable" in b2["error"]["reasons"]
    assert b2["error"]["blender"]["available"] is False
    # 状态端点：开关开了但 Blender 不可用 → execution_enabled 仍为 false
    st = api_client.get("/api/v2/render/status").json()
    assert st["execution_switch_enabled"] is True
    assert st["execution_enabled"] is False
    assert st["has_rendered_output"] is False
    monkeypatch.delenv(RENDER_EXECUTION_ENV, raising=False)

    # C5 起：开关打开且探测到 Blender 会真执行；这里 mock 一个不存在的可执行路径 → 诚实失败（executed=false）
    import ais.api_render as api_render_mod

    fake_exec = str(tmp_path / "no-such-blender-binary")
    fake_status = BlenderRuntimeStatus(
        available=True,
        executable=fake_exec,
        version="4.2.1",
        reasons=[],
        version_tuple=(4, 2, 1),
    )
    monkeypatch.setattr(api_render_mod, "probe_blender", lambda: fake_status)
    monkeypatch.setenv(RENDER_EXECUTION_ENV, "true")
    r3 = api_client.post("/api/v2/render/execute", json={"preset": "studio", "source_file": "part.glb"})
    assert r3.status_code == 502, r3.text
    b3 = r3.json()
    assert b3["ok"] is False and b3["executed"] is False and b3["has_rendered_output"] is False
    assert b3["error"]["code"] == "BLENDER_LAUNCH_FAILED"
    assert '"executed": true' not in json.dumps(b3) and '"executed":true' not in json.dumps(b3)
    st2 = api_client.get("/api/v2/render/status").json()
    assert st2["blender"]["available"] is True and st2["blender"]["version"] == "4.2.1"
    assert st2["execution_enabled"] is True
    assert st2["real_execution_supported"] is True
    monkeypatch.delenv(RENDER_EXECUTION_ENV, raising=False)


def test_api_existing_endpoints_unaffected_by_render_router(api_client):
    r = api_client.get("/api/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    r = api_client.get("/api/v2/engineering/materials")
    assert r.status_code == 200 and r.json()["module"] == "engineering_materials"
    r = api_client.get("/api/v2/templates")
    assert r.status_code == 200 and r.json()["module"] == "part_templates"
    r = api_client.get("/api/v2/knowledge-base/rules")
    assert r.status_code == 200 and r.json()["count"] >= 25
    # 既有导出端点仍在 OpenAPI 里（未删改）
    schema = api_client.get("/api/openapi.json").json()
    paths = schema["paths"]
    assert "/api/v2/export/glb" in paths
    assert "/api/v2/render/status" in paths
    assert "/api/v2/render/plan" in paths
    assert "/api/v2/render/export-bundle" in paths
    assert "/api/v2/render/execute" in paths


# --------------------------------------------------------------------------- #
# 8) 新文件不含本机绝对路径 / 密钥形态
# --------------------------------------------------------------------------- #
def test_new_files_have_no_local_paths_or_secrets():
    root = Path(__file__).resolve().parents[2]
    rel_files = [
        "ais/render/__init__.py",
        "ais/render/errors.py",
        "ais/render/scene.py",
        "ais/render/animation.py",
        "ais/render/probe.py",
        "ais/render/blender_export.py",
        "ais/api_render.py",
        "tests/unit/test_render_blender.py",
    ]
    forbidden = _FORBIDDEN_PATH_TOKENS
    for rel in rel_files:
        p = root / rel
        assert p.is_file(), rel
        text = p.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"{rel} contains forbidden token {token!r}"
        # 新文件自身也不应包含真实的密钥形态
        assert scan_text_for_leaks(text) == [], rel
