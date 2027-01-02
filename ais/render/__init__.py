"""选项 B 第四棒：动画 / 渲染 / Blender 导出框架（纯本地、零新依赖、零外呼、零费用）。

模块：
  * :mod:`ais.render.scene`          场景与渲染契约（强校验 Pydantic 模型 + 棚拍/转台预设工厂）
  * :mod:`ais.render.animation`      关键帧 / 缓动插值 / 转台、爆炸图、环绕运镜纯数学预设
  * :mod:`ais.render.probe`          Blender 运行时诚实探测（只读、可依赖注入 mock）
  * :mod:`ais.render.blender_export` Blender ``bpy`` 脚本生成 + 确定性 ``.zip`` 工程包
  * :mod:`ais.render.errors`         结构化错误 :class:`RenderError`
  * :mod:`ais.render.executor`       C5 Blender 真执行链路（无头进程 + 超时强杀进程组 + 输出魔数/尺寸回读校验）

诚实边界：默认只做场景契约、纯数学动画、脚本与工程包生成（dry-run）；
真实渲染由 :func:`ais.render.executor.execute_blender_render` 完成——仅当执行开关打开 **且**
本机安装真实 Blender（>= 4.2）时才会启动无头进程；失败/超时/输出校验不通过一律 ``executed=false``。
没有 Blender 时探测诚实返回 ``available=false, reasons=["blender_not_found"]``。
"""

from __future__ import annotations

from ais.render.animation import (
    EASE_MODES,
    AnimationTrack,
    Keyframe,
    PoseSample,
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
    RENDER_MODES,
    export_blender_bundle_bytes,
    generate_blender_script,
    scan_text_for_leaks,
)
from ais.render.errors import RenderError
from ais.render.executor import (
    RENDER_EXECUTE_ENV,
    BlenderExecutionResult,
    execute_blender_render,
)
from ais.render.probe import (
    MINIMUM_SUPPORTED_VERSION,
    BlenderRuntimeStatus,
    parse_blender_version,
    probe_blender,
)
from ais.render.scene import (
    ALLOWED_ASSET_SUFFIXES,
    ENGINES,
    LIGHT_TYPES,
    MATERIAL_PRESET_IDS,
    OUTPUT_FORMATS,
    CameraSpec,
    LightSpec,
    RenderScene,
    RenderSettings,
    SceneAsset,
    make_studio_scene,
    make_turntable_scene,
    scene_from_dict,
    validate_asset_filename,
    validation_issues,
)

__all__ = [
    "ALLOWED_ASSET_SUFFIXES",
    "BUNDLE_MANIFEST_VERSION",
    "EASE_MODES",
    "ENGINES",
    "HONESTY_NOTE_BUNDLE",
    "HONESTY_NOTE_SCRIPT",
    "LIGHT_TYPES",
    "MATERIAL_PRESET_IDS",
    "MINIMUM_SUPPORTED_VERSION",
    "OUTPUT_FORMATS",
    "RENDER_MODES",
    "RENDER_EXECUTE_ENV",
    "AnimationTrack",
    "BlenderExecutionResult",
    "BlenderRuntimeStatus",
    "CameraSpec",
    "Keyframe",
    "LightSpec",
    "PoseSample",
    "RenderError",
    "RenderScene",
    "RenderSettings",
    "SceneAsset",
    "apply_ease",
    "camera_orbit_animation",
    "evaluate_track",
    "execute_blender_render",
    "exploded_view_animation",
    "export_blender_bundle_bytes",
    "generate_blender_script",
    "look_at_euler_xyz_deg",
    "make_studio_scene",
    "make_turntable_scene",
    "parse_blender_version",
    "probe_blender",
    "scan_text_for_leaks",
    "scene_from_dict",
    "summarize_tracks",
    "turntable_animation",
    "validate_asset_filename",
    "validate_tracks",
    "validation_issues",
]
