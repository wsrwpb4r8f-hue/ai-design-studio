"""选项 B 第四棒：动画 / 渲染 / Blender 导出框架 —— 场景与渲染契约。

纯本地、纯数据契约（Pydantic v2 强校验）：不调用任何外部服务、不启动 Blender、
不产生任何伪造的渲染结果。所有数值单位都用**场景逻辑单位**（``unit`` = ``m`` 或 ``mm``），
资产只引用**逻辑文件名（basename）**，绝不存储本机绝对路径。

主要模型：
  * :class:`CameraSpec`   透视 / 正交相机（位置、目标点、焦距 mm、sensor 宽度 mm、裁剪面）
  * :class:`LightSpec`    ``sun`` / ``area`` / ``point`` / ``spot`` 灯光（sRGB 0–1 颜色、能量、位置/方向）
  * :class:`RenderSettings`  ``CYCLES`` / ``EEVEE_NEXT`` / ``WORKBENCH``、分辨率 64..7680、
    fps 1..120、samples、``PNG`` / ``EXR`` / ``MP4`` 输出声明、透明背景等
  * :class:`SceneAsset`   引用已有 ``.glb`` / ``.stl`` / ``.step`` / ``.stp`` 文件名
    （只存 basename，绝不硬编码本机绝对路径）、位姿（position + rotation_deg + scale，Z 向上为默认）、
    绑定 :data:`ais.export.glb.MATERIAL_PRESETS` 中的 6 个 PBR 材质预设名
  * :class:`RenderScene`  顶层场景：单位、up_axis、世界环境色、资产列表、相机、灯光、渲染配置

预设场景工厂：
  * :func:`make_studio_scene`    三点布光 + 棚拍默认相机
  * :func:`make_turntable_scene` 360° 转台展示（帧范围覆盖整圈转台动画）

校验失败抛 ``pydantic.ValidationError``（含错误 type / 定位）；跨对象语义辅助
:func:`scene_from_dict` 把校验错误包装成 :class:`ais.render.errors.RenderError`
（``code="INVALID_SCENE"`` + ``issues``）。
"""

from __future__ import annotations

import math
import re
from typing import Any, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from pydantic_core import PydanticCustomError

from ais.export.glb import MATERIAL_PRESETS, GlbExportError, resolve_material
from ais.render.errors import RenderError

Vec3 = tuple[float, float, float]

# --------------------------------------------------------------------------- #
# 常量（对外公布，供测试与文档引用）
# --------------------------------------------------------------------------- #
SAFE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,63}$"
SAFE_BASENAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}$"
_SAFE_ID_RE = re.compile(SAFE_ID_PATTERN)
_SAFE_BASENAME_RE = re.compile(SAFE_BASENAME_PATTERN)

ALLOWED_ASSET_SUFFIXES: tuple[str, ...] = (".glb", ".stl", ".step", ".stp")
MATERIAL_PRESET_IDS: tuple[str, ...] = tuple(sorted(MATERIAL_PRESETS))

CAMERA_TYPES: tuple[str, ...] = ("perspective", "orthographic")
LIGHT_TYPES: tuple[str, ...] = ("sun", "area", "point", "spot")
ENGINES: tuple[str, ...] = ("CYCLES", "EEVEE_NEXT", "WORKBENCH")
OUTPUT_FORMATS: tuple[str, ...] = ("PNG", "EXR", "MP4")
UP_AXES: tuple[str, ...] = ("Z", "Y")
UNITS: tuple[str, ...] = ("m", "mm")

RESOLUTION_MIN, RESOLUTION_MAX = 64, 7680
FPS_MIN, FPS_MAX = 1, 120
RESOLUTION_PERCENTAGE_MIN, RESOLUTION_PERCENTAGE_MAX = 1, 100
SAMPLES_MIN, SAMPLES_MAX = 1, 65536
FRAME_MIN, FRAME_MAX = 0, 1_000_000
FOCAL_LENGTH_MM_MIN, FOCAL_LENGTH_MM_MAX = 8.0, 1200.0
SENSOR_WIDTH_MM_MIN, SENSOR_WIDTH_MM_MAX = 4.0, 200.0
ORTHO_SCALE_MIN, ORTHO_SCALE_MAX = 1e-4, 1e5
CLIP_START_MIN, CLIP_START_MAX = 1e-4, 1e5
CLIP_END_MIN, CLIP_END_MAX = 1e-2, 1e6
ENERGY_MAX = 1.0e6
LIGHT_SIZE_MIN, LIGHT_SIZE_MAX = 1e-4, 1e4
SPOT_SIZE_DEG_MIN, SPOT_SIZE_DEG_MAX = 1.0, 180.0
WORLD_STRENGTH_MAX = 100.0
COORD_LIMIT = 1.0e7
SCALE_MAX = 1.0e6
MAX_ASSETS = 256
MAX_LIGHTS = 64

#: 顶点方向与位置重合的判定阈值（场景单位）
DEGENERATE_EPS = 1e-9


# --------------------------------------------------------------------------- #
# 通用校验辅助
# --------------------------------------------------------------------------- #
def _reject_bool(value: Any, label: str) -> None:
    if isinstance(value, bool):
        raise PydanticCustomError("invalid_number", f"{label} must be a number, not bool")


def _finite_float(value: Any, label: str) -> float:
    _reject_bool(value, label)
    if not isinstance(value, (int, float)):
        raise PydanticCustomError("invalid_number", f"{label} must be a number")
    out = float(value)
    if not math.isfinite(out):
        raise PydanticCustomError("non_finite_number", f"{label} must be finite (no NaN/inf)")
    return out


def _vec3(
    value: Any,
    label: str,
    *,
    limit: float = COORD_LIMIT,
    unit_range: bool = False,
    positive: bool = False,
    non_negative: bool = False,
) -> Vec3:
    if isinstance(value, (str, bytes)) or not isinstance(value, (tuple, list)) or len(value) != 3:
        raise PydanticCustomError("invalid_vec3", f"{label} must be a 3-number vector [x, y, z]")
    out: list[float] = []
    for c in value:
        cf = _finite_float(c, label)
        if abs(cf) > limit:
            raise PydanticCustomError("number_out_of_range", f"{label} component magnitude exceeds {limit}")
        out.append(cf)
    if unit_range and any(c < 0.0 or c > 1.0 for c in out):
        raise PydanticCustomError("color_out_of_range", f"{label} components must be within sRGB 0..1")
    if positive and any(c <= 0.0 for c in out):
        raise PydanticCustomError("scale_out_of_range", f"{label} components must be > 0")
    if non_negative and any(c < 0.0 for c in out):
        raise PydanticCustomError("number_out_of_range", f"{label} components must be >= 0")
    return (out[0], out[1], out[2])


def _bounded_float(value: Any, label: str, lo: float, hi: float) -> float:
    out = _finite_float(value, label)
    if out < lo or out > hi:
        raise PydanticCustomError("number_out_of_range", f"{label} must be within [{lo}, {hi}], got {out}")
    return out


def _bounded_int(value: Any, label: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PydanticCustomError("invalid_integer", f"{label} must be an integer")
    if value < lo or value > hi:
        raise PydanticCustomError("number_out_of_range", f"{label} must be within [{lo}, {hi}], got {value}")
    return int(value)


def _safe_identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID_RE.match(value):
        raise PydanticCustomError(
            "invalid_identifier",
            f"{label} must match {SAFE_ID_PATTERN} (letters, digits, '_' or '-', 1..64 chars)",
        )
    return value


def _norm(v: Vec3) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _cross(a: Vec3, b: Vec3) -> Vec3:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _normalize(v: Vec3) -> Vec3:
    n = _norm(v)
    if n <= DEGENERATE_EPS:
        raise RenderError("INVALID_PARAMETER", "cannot normalize a zero-length vector")
    return (v[0] / n, v[1] / n, v[2] / n)


def validate_asset_filename(name: Any) -> str:
    """校验资产文件名必须是**纯 basename**（无路径分隔符 / 无 ``..`` / 后缀合法）。"""
    if not isinstance(name, str) or not name.strip():
        raise RenderError("INVALID_ASSET_NAME", "asset filename must be a non-empty string")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise RenderError("UNSAFE_ASSET_NAME", "asset filename contains control characters")
    if "/" in name or "\\" in name or ":" in name or ".." in name:
        raise RenderError(
            "UNSAFE_ASSET_NAME",
            "asset filename must be a plain basename (no path separators, drive letters, or '..')",
        )
    if not _SAFE_BASENAME_RE.match(name):
        raise RenderError(
            "UNSAFE_ASSET_NAME",
            f"asset filename must match {SAFE_BASENAME_PATTERN}",
        )
    suffix = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if suffix not in ALLOWED_ASSET_SUFFIXES:
        raise RenderError(
            "UNSUPPORTED_ASSET_FORMAT",
            f"asset filename must end with one of {list(ALLOWED_ASSET_SUFFIXES)}",
        )
    return name


# --------------------------------------------------------------------------- #
# CameraSpec
# --------------------------------------------------------------------------- #
class CameraSpec(BaseModel):
    """相机契约（透视 / 正交）。

    * ``position`` / ``target``：世界坐标（场景逻辑单位）；两者不得重合，视线不得与
      世界 Z 轴平行（否则 look-at 退化）。
    * ``focal_length_mm`` / ``sensor_width_mm``：仅透视相机使用（Blender 语义）。
    * ``ortho_scale``：仅正交相机使用的视图宽度（场景单位）。
    * ``clip_start`` / ``clip_end``：剪裁面距离（场景单位，``clip_end > clip_start > 0``）。
    """

    model_config = ConfigDict(extra="forbid")

    id: str = "camera_main"
    type: Literal["perspective", "orthographic"] = "perspective"
    position: Vec3 = (2.6, -3.8, 2.2)
    target: Vec3 = (0.0, 0.0, 0.35)
    focal_length_mm: float = 50.0
    sensor_width_mm: float = 36.0
    ortho_scale: float = 2.0
    clip_start: float = 0.01
    clip_end: float = 1000.0

    @field_validator("id", mode="before")
    @classmethod
    def _v_id(cls, v: Any) -> str:
        return _safe_identifier(v, "camera.id")

    @field_validator("position", "target", mode="before")
    @classmethod
    def _v_pos(cls, v: Any, info: Any) -> Vec3:
        return _vec3(v, f"camera.{info.field_name}")

    @field_validator("focal_length_mm", mode="before")
    @classmethod
    def _v_focal(cls, v: Any) -> float:
        return _bounded_float(v, "camera.focal_length_mm", FOCAL_LENGTH_MM_MIN, FOCAL_LENGTH_MM_MAX)

    @field_validator("sensor_width_mm", mode="before")
    @classmethod
    def _v_sensor(cls, v: Any) -> float:
        return _bounded_float(v, "camera.sensor_width_mm", SENSOR_WIDTH_MM_MIN, SENSOR_WIDTH_MM_MAX)

    @field_validator("ortho_scale", mode="before")
    @classmethod
    def _v_ortho(cls, v: Any) -> float:
        return _bounded_float(v, "camera.ortho_scale", ORTHO_SCALE_MIN, ORTHO_SCALE_MAX)

    @field_validator("clip_start", mode="before")
    @classmethod
    def _v_clip_start(cls, v: Any) -> float:
        return _bounded_float(v, "camera.clip_start", CLIP_START_MIN, CLIP_START_MAX)

    @field_validator("clip_end", mode="before")
    @classmethod
    def _v_clip_end(cls, v: Any) -> float:
        return _bounded_float(v, "camera.clip_end", CLIP_END_MIN, CLIP_END_MAX)

    @model_validator(mode="after")
    def _v_geometry(self) -> "CameraSpec":
        d = (self.target[0] - self.position[0], self.target[1] - self.position[1], self.target[2] - self.position[2])
        if _norm(d) <= DEGENERATE_EPS:
            raise PydanticCustomError(
                "camera_degenerate",
                "camera position and target must differ (degenerate view direction)",
            )
        if _norm(_cross(d, (0.0, 0.0, 1.0))) <= DEGENERATE_EPS:
            raise PydanticCustomError(
                "camera_up_parallel",
                "camera view direction must not be parallel to world Z up (degenerate look-at)",
            )
        if self.clip_end <= self.clip_start:
            raise PydanticCustomError("clip_range_invalid", "camera.clip_end must be > camera.clip_start")
        return self


# --------------------------------------------------------------------------- #
# LightSpec
# --------------------------------------------------------------------------- #
class LightSpec(BaseModel):
    """灯光契约：``sun`` / ``area`` / ``point`` / ``spot``。

    * ``color_srgb``：sRGB 0–1（生成 Blender 脚本时再换算为线性 RGB）。
    * ``energy``：直接映射到 Blender ``light.energy``（SUN 为辐照度 W/m²，其余为功率 W）；
      本契约不做物理单位换算，数值需按场景尺度自行调整。
    * ``location``：AREA / POINT / SPOT 的位置（SUN 忽略位置）。
    * ``direction``：光的传播方向向量（SUN / AREA / SPOT 必填非零；POINT 各向同性，忽略方向）。
    * ``size``：AREA 尺寸；``spot_size_deg`` / ``spot_blend``：SPOT 锥角与边缘混合。
    """

    model_config = ConfigDict(extra="forbid")

    id: str = "light_main"
    type: Literal["sun", "area", "point", "spot"] = "area"
    color_srgb: Vec3 = (1.0, 1.0, 1.0)
    energy: float = 300.0
    location: Vec3 = (1.8, -2.2, 2.6)
    direction: Vec3 = (0.0, 0.0, -1.0)
    size: float = 1.0
    spot_size_deg: float = 45.0
    spot_blend: float = 0.15

    @field_validator("id", mode="before")
    @classmethod
    def _v_id(cls, v: Any) -> str:
        return _safe_identifier(v, "light.id")

    @field_validator("color_srgb", mode="before")
    @classmethod
    def _v_color(cls, v: Any) -> Vec3:
        return _vec3(v, "light.color_srgb", limit=COORD_LIMIT, unit_range=True)

    @field_validator("location", mode="before")
    @classmethod
    def _v_loc(cls, v: Any) -> Vec3:
        return _vec3(v, "light.location")

    @field_validator("direction", mode="before")
    @classmethod
    def _v_dir(cls, v: Any) -> Vec3:
        return _vec3(v, "light.direction", limit=1.0e6)

    @field_validator("energy", mode="before")
    @classmethod
    def _v_energy(cls, v: Any) -> float:
        out = _finite_float(v, "light.energy")
        if out <= 0.0 or out > ENERGY_MAX:
            raise PydanticCustomError("energy_out_of_range", f"light.energy must be in (0, {ENERGY_MAX}]")
        return out

    @field_validator("size", mode="before")
    @classmethod
    def _v_size(cls, v: Any) -> float:
        return _bounded_float(v, "light.size", LIGHT_SIZE_MIN, LIGHT_SIZE_MAX)

    @field_validator("spot_size_deg", mode="before")
    @classmethod
    def _v_spot_size(cls, v: Any) -> float:
        return _bounded_float(v, "light.spot_size_deg", SPOT_SIZE_DEG_MIN, SPOT_SIZE_DEG_MAX)

    @field_validator("spot_blend", mode="before")
    @classmethod
    def _v_spot_blend(cls, v: Any) -> float:
        return _bounded_float(v, "light.spot_blend", 0.0, 1.0)

    @model_validator(mode="after")
    def _v_direction(self) -> "LightSpec":
        if self.type in ("sun", "area", "spot") and _norm(self.direction) <= DEGENERATE_EPS:
            raise PydanticCustomError(
                "light_direction_degenerate",
                f"light.direction must be non-zero for type {self.type!r}",
            )
        return self


# --------------------------------------------------------------------------- #
# RenderSettings
# --------------------------------------------------------------------------- #
class RenderSettings(BaseModel):
    """渲染配置声明（只描述参数，不在这里执行渲染）。"""

    model_config = ConfigDict(extra="forbid")

    engine: Literal["CYCLES", "EEVEE_NEXT", "WORKBENCH"] = "CYCLES"
    resolution_x: int = 1280
    resolution_y: int = 720
    resolution_percentage: int = 100
    fps: int = 24
    frame_start: int = 1
    frame_end: int = 1
    samples: int = 64
    output_format: Literal["PNG", "EXR", "MP4"] = "PNG"
    film_transparent: bool = False
    output_basename: str = "render_output"

    @field_validator("resolution_x", "resolution_y", mode="before")
    @classmethod
    def _v_res(cls, v: Any, info: Any) -> int:
        return _bounded_int(v, f"render.{info.field_name}", RESOLUTION_MIN, RESOLUTION_MAX)

    @field_validator("resolution_percentage", mode="before")
    @classmethod
    def _v_pct(cls, v: Any) -> int:
        return _bounded_int(
            v, "render.resolution_percentage", RESOLUTION_PERCENTAGE_MIN, RESOLUTION_PERCENTAGE_MAX
        )

    @field_validator("fps", mode="before")
    @classmethod
    def _v_fps(cls, v: Any) -> int:
        return _bounded_int(v, "render.fps", FPS_MIN, FPS_MAX)

    @field_validator("frame_start", "frame_end", mode="before")
    @classmethod
    def _v_frame(cls, v: Any, info: Any) -> int:
        return _bounded_int(v, f"render.{info.field_name}", FRAME_MIN, FRAME_MAX)

    @field_validator("samples", mode="before")
    @classmethod
    def _v_samples(cls, v: Any) -> int:
        return _bounded_int(v, "render.samples", SAMPLES_MIN, SAMPLES_MAX)

    @field_validator("output_basename", mode="before")
    @classmethod
    def _v_basename(cls, v: Any) -> str:
        if not isinstance(v, str) or not v or ".." in v or not _SAFE_BASENAME_RE.match(v):
            raise PydanticCustomError(
                "invalid_output_basename",
                f"render.output_basename must match {SAFE_BASENAME_PATTERN} and contain no '..'",
            )
        return v

    @model_validator(mode="after")
    def _v_range(self) -> "RenderSettings":
        if self.frame_end < self.frame_start:
            raise PydanticCustomError(
                "frame_range_invalid",
                "render.frame_end must be >= render.frame_start",
            )
        return self


# --------------------------------------------------------------------------- #
# SceneAsset
# --------------------------------------------------------------------------- #
class SceneAsset(BaseModel):
    """场景资产：只引用逻辑文件名（basename）+ 位姿 + PBR 材质预设名。"""

    model_config = ConfigDict(extra="forbid")

    asset_id: str
    source_file: str
    material: str = "aluminum_6061"
    position: Vec3 = (0.0, 0.0, 0.0)
    rotation_deg: Vec3 = (0.0, 0.0, 0.0)
    scale: Vec3 = (1.0, 1.0, 1.0)

    @field_validator("asset_id", mode="before")
    @classmethod
    def _v_id(cls, v: Any) -> str:
        return _safe_identifier(v, "asset.asset_id")

    @field_validator("source_file", mode="before")
    @classmethod
    def _v_source(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise PydanticCustomError("invalid_asset_filename", "asset.source_file must be a non-empty basename")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in v):
            raise PydanticCustomError("unsafe_asset_filename", "asset.source_file contains control characters")
        if "/" in v or "\\" in v or ":" in v or ".." in v:
            raise PydanticCustomError(
                "unsafe_asset_filename",
                "asset.source_file must be a plain basename (no path separators, drive letter, or '..')",
            )
        if not _SAFE_BASENAME_RE.match(v):
            raise PydanticCustomError(
                "invalid_asset_filename",
                f"asset.source_file must match {SAFE_BASENAME_PATTERN}",
            )
        suffix = "." + v.rsplit(".", 1)[-1].lower() if "." in v else ""
        if suffix not in ALLOWED_ASSET_SUFFIXES:
            raise PydanticCustomError(
                "unsupported_asset_format",
                f"asset.source_file must end with one of {list(ALLOWED_ASSET_SUFFIXES)}",
            )
        return v

    @field_validator("material", mode="before")
    @classmethod
    def _v_material(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise PydanticCustomError("unknown_material", "asset.material must be a material preset id")
        try:
            preset = resolve_material(v)
        except GlbExportError:
            raise PydanticCustomError(
                "unknown_material",
                f"unknown material preset {v.strip()[:60]!r}; available: {list(MATERIAL_PRESET_IDS)}",
            ) from None
        return preset.id

    @field_validator("position", "rotation_deg", mode="before")
    @classmethod
    def _v_pose(cls, v: Any, info: Any) -> Vec3:
        return _vec3(v, f"asset.{info.field_name}")

    @field_validator("scale", mode="before")
    @classmethod
    def _v_scale(cls, v: Any) -> Vec3:
        return _vec3(v, "asset.scale", limit=SCALE_MAX, positive=True)

    @model_validator(mode="after")
    def _v_scale_bounds(self) -> "SceneAsset":
        if any(c > SCALE_MAX for c in self.scale):
            raise PydanticCustomError("scale_out_of_range", f"asset.scale components must be <= {SCALE_MAX}")
        return self


# --------------------------------------------------------------------------- #
# RenderScene
# --------------------------------------------------------------------------- #
class RenderScene(BaseModel):
    """顶层场景契约：世界环境、资产、相机、灯光与渲染配置。"""

    model_config = ConfigDict(extra="forbid")

    scene_id: str = "scene_main"
    unit: Literal["m", "mm"] = "m"
    up_axis: Literal["Z", "Y"] = "Z"
    world_color_srgb: Vec3 = (0.05, 0.055, 0.06)
    world_strength: float = 1.0
    assets: list[SceneAsset] = Field(default_factory=list, max_length=MAX_ASSETS)
    camera: CameraSpec = Field(default_factory=CameraSpec)
    lights: list[LightSpec] = Field(default_factory=list, max_length=MAX_LIGHTS)
    render: RenderSettings = Field(default_factory=RenderSettings)

    @field_validator("scene_id", mode="before")
    @classmethod
    def _v_id(cls, v: Any) -> str:
        return _safe_identifier(v, "scene_id")

    @field_validator("world_color_srgb", mode="before")
    @classmethod
    def _v_world_color(cls, v: Any) -> Vec3:
        return _vec3(v, "world_color_srgb", limit=COORD_LIMIT, unit_range=True)

    @field_validator("world_strength", mode="before")
    @classmethod
    def _v_world_strength(cls, v: Any) -> float:
        return _bounded_float(v, "world_strength", 0.0, WORLD_STRENGTH_MAX)

    @model_validator(mode="after")
    def _v_unique(self) -> "RenderScene":
        seen_assets: set[str] = set()
        for a in self.assets:
            if a.asset_id in seen_assets:
                raise PydanticCustomError("duplicate_asset_id", f"duplicate asset_id {a.asset_id!r}")
            seen_assets.add(a.asset_id)
        seen_lights: set[str] = set()
        for light in self.lights:
            if light.id in seen_lights:
                raise PydanticCustomError("duplicate_light_id", f"duplicate light id {light.id!r}")
            if light.id in seen_assets:
                raise PydanticCustomError(
                    "duplicate_identifier",
                    f"light id {light.id!r} collides with an asset_id",
                )
            if light.id == self.camera.id:
                raise PydanticCustomError(
                    "duplicate_identifier",
                    f"light id {light.id!r} collides with camera.id",
                )
            seen_lights.add(light.id)
        if self.camera.id in seen_assets:
            raise PydanticCustomError(
                "duplicate_identifier",
                f"camera.id {self.camera.id!r} collides with an asset_id",
            )
        return self

    # ---- 只读辅助 -------------------------------------------------------- #
    @property
    def asset_ids(self) -> list[str]:
        return [a.asset_id for a in self.assets]

    @property
    def light_ids(self) -> list[str]:
        return [light.id for light in self.lights]

    @property
    def unit_scale_length(self) -> float:
        """Blender ``scene.unit_settings.scale_length``：m → 1.0，mm → 0.001。"""
        return 1.0 if self.unit == "m" else 0.001

    @property
    def frame_count(self) -> int:
        return self.render.frame_end - self.render.frame_start + 1

    def asset_by_id(self, asset_id: str) -> SceneAsset | None:
        for a in self.assets:
            if a.asset_id == asset_id:
                return a
        return None

    def used_materials(self) -> list[str]:
        return sorted({a.material for a in self.assets})

    def material_preset_summary(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for mid in self.used_materials():
            meta = MATERIAL_PRESETS[mid].to_metadata()
            out[mid] = {
                "label": meta["label"],
                "material_library_id": meta["material_library_id"],
                "metallic": meta["metallic"],
                "roughness": meta["roughness"],
                "base_color_linear": meta["base_color_linear"],
                "base_color_srgb_8bit": meta["base_color_srgb_8bit"],
                "note": meta["note"],
            }
        return out


def validation_issues(exc: ValidationError) -> list[dict[str, Any]]:
    """把 Pydantic ``ValidationError`` 压成可 JSON 序列化的 issues 列表。"""
    issues: list[dict[str, Any]] = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in err.get("loc", ())) or "<root>"
        issues.append({"loc": loc, "type": str(err.get("type", "value_error")), "message": str(err.get("msg", ""))})
    return issues


def scene_from_dict(data: Any) -> RenderScene:
    """从 dict 构建 :class:`RenderScene`；校验失败抛 ``RenderError(INVALID_SCENE, issues=...)``。"""
    if not isinstance(data, dict):
        raise RenderError("INVALID_SCENE", "scene 必须是 JSON 对象")
    try:
        return RenderScene.model_validate(data)
    except ValidationError as exc:
        raise RenderError("INVALID_SCENE", "scene 校验失败（详见 issues）", issues=validation_issues(exc)) from None


# --------------------------------------------------------------------------- #
# 预设场景工厂
# --------------------------------------------------------------------------- #
def _aim_direction(location: Vec3, target: Vec3) -> Vec3:
    return _normalize((target[0] - location[0], target[1] - location[1], target[2] - location[2]))


def _coerce_assets(assets: Sequence[SceneAsset | dict[str, Any]]) -> list[SceneAsset]:
    out: list[SceneAsset] = []
    for item in assets:
        if isinstance(item, SceneAsset):
            out.append(item)
        else:
            out.append(SceneAsset.model_validate(item))
    return out


def make_studio_scene(
    source_file: str | None = None,
    *,
    assets: Sequence[SceneAsset | dict[str, Any]] | None = None,
    asset_id: str = "part_main",
    material: str = "aluminum_6061",
    scene_id: str = "studio_scene",
    unit: str = "m",
    up_axis: str = "Z",
    engine: str = "CYCLES",
    resolution_x: int = 1280,
    resolution_y: int = 720,
    fps: int = 24,
    frame_start: int = 1,
    frame_end: int = 1,
    samples: int = 64,
    output_format: str = "PNG",
    film_transparent: bool = False,
    output_basename: str = "studio_render",
) -> RenderScene:
    """棚拍预设：三点布光（key / fill / rim 均为 AREA）+ 默认 3/4 视角相机。

    资产来源二选一：``source_file``（默认 ``asset_id`` / ``material`` 生成单个资产）
    或 ``assets``（显式资产列表）；两者同时给出 → ``RenderError(INVALID_PARAMETER)``。
    光源朝世界点 ``(0, 0, 0.35)`` 照射，能量按 1 m 级小零件棚拍量级取参考值（可再调）。
    """
    if source_file is not None and assets is not None:
        raise RenderError("INVALID_PARAMETER", "source_file 与 assets 只能提供其一")
    if assets is not None:
        asset_list = _coerce_assets(assets)
    elif source_file is not None:
        asset_list = [SceneAsset(asset_id=asset_id, source_file=source_file, material=material)]
    else:
        asset_list = []

    aim_point: Vec3 = (0.0, 0.0, 0.35)
    key_loc: Vec3 = (1.8, -2.2, 2.6)
    fill_loc: Vec3 = (-2.4, -1.8, 1.4)
    rim_loc: Vec3 = (-0.6, 2.6, 2.4)
    lights = [
        LightSpec(
            id="light_key",
            type="area",
            color_srgb=(1.0, 0.96, 0.90),
            energy=320.0,
            location=key_loc,
            direction=_aim_direction(key_loc, aim_point),
            size=1.2,
        ),
        LightSpec(
            id="light_fill",
            type="area",
            color_srgb=(0.88, 0.93, 1.0),
            energy=120.0,
            location=fill_loc,
            direction=_aim_direction(fill_loc, aim_point),
            size=1.6,
        ),
        LightSpec(
            id="light_rim",
            type="area",
            color_srgb=(1.0, 1.0, 1.0),
            energy=260.0,
            location=rim_loc,
            direction=_aim_direction(rim_loc, aim_point),
            size=1.0,
        ),
    ]
    camera = CameraSpec(
        id="camera_main",
        type="perspective",
        position=(2.6, -3.8, 2.2),
        target=aim_point,
        focal_length_mm=50.0,
        sensor_width_mm=36.0,
        clip_start=0.01,
        clip_end=100.0,
    )
    render = RenderSettings(
        engine=engine,
        resolution_x=resolution_x,
        resolution_y=resolution_y,
        fps=fps,
        frame_start=frame_start,
        frame_end=frame_end,
        samples=samples,
        output_format=output_format,
        film_transparent=film_transparent,
        output_basename=output_basename,
    )
    return RenderScene(
        scene_id=scene_id,
        unit=unit,
        up_axis=up_axis,
        world_color_srgb=(0.045, 0.048, 0.055),
        world_strength=1.0,
        assets=asset_list,
        camera=camera,
        lights=lights,
        render=render,
    )


def make_turntable_scene(
    source_file: str | None = None,
    *,
    assets: Sequence[SceneAsset | dict[str, Any]] | None = None,
    asset_id: str = "part_main",
    material: str = "aluminum_6061",
    scene_id: str = "turntable_scene",
    unit: str = "m",
    up_axis: str = "Z",
    frames: int = 120,
    fps: int = 30,
    engine: str = "EEVEE_NEXT",
    resolution_x: int = 1280,
    resolution_y: int = 720,
    samples: int = 32,
    output_format: str = "MP4",
    film_transparent: bool = False,
    output_basename: str = "turntable_render",
) -> RenderScene:
    """360° 转台展示预设：俯视 3/4 机位 + 三点布光，帧范围 ``1..frames``。

    转台上的物体本身不动相机：配合 :func:`ais.render.animation.turntable_animation`
    生成绕 Z 轴的整圈旋转轨道（默认 ``start_frame=1, frames=scene.frame_count`` 即首尾闭环）。
    默认引擎 ``EEVEE_NEXT``（快速动画预览）+ ``MP4`` 输出声明；需要路径追踪可改成 ``CYCLES`` + ``PNG``。
    """
    if source_file is not None and assets is not None:
        raise RenderError("INVALID_PARAMETER", "source_file 与 assets 只能提供其一")
    if isinstance(frames, bool) or not isinstance(frames, int) or frames < 2 or frames > FRAME_MAX:
        raise RenderError("INVALID_PARAMETER", f"frames must be an integer within [2, {FRAME_MAX}]")
    if assets is not None:
        asset_list = _coerce_assets(assets)
    elif source_file is not None:
        asset_list = [SceneAsset(asset_id=asset_id, source_file=source_file, material=material)]
    else:
        asset_list = []

    aim_point: Vec3 = (0.0, 0.0, 0.35)
    key_loc: Vec3 = (2.0, -2.0, 2.8)
    fill_loc: Vec3 = (-2.2, -1.4, 1.5)
    rim_loc: Vec3 = (0.0, 2.6, 2.4)
    lights = [
        LightSpec(
            id="light_key",
            type="area",
            color_srgb=(1.0, 0.96, 0.90),
            energy=300.0,
            location=key_loc,
            direction=_aim_direction(key_loc, aim_point),
            size=1.2,
        ),
        LightSpec(
            id="light_fill",
            type="area",
            color_srgb=(0.88, 0.93, 1.0),
            energy=100.0,
            location=fill_loc,
            direction=_aim_direction(fill_loc, aim_point),
            size=1.6,
        ),
        LightSpec(
            id="light_rim",
            type="area",
            color_srgb=(1.0, 1.0, 1.0),
            energy=220.0,
            location=rim_loc,
            direction=_aim_direction(rim_loc, aim_point),
            size=1.0,
        ),
    ]
    camera = CameraSpec(
        id="camera_main",
        type="perspective",
        position=(0.0, -4.6, 1.7),
        target=aim_point,
        focal_length_mm=50.0,
        sensor_width_mm=36.0,
        clip_start=0.01,
        clip_end=100.0,
    )
    render = RenderSettings(
        engine=engine,
        resolution_x=resolution_x,
        resolution_y=resolution_y,
        fps=fps,
        frame_start=1,
        frame_end=frames,
        samples=samples,
        output_format=output_format,
        film_transparent=film_transparent,
        output_basename=output_basename,
    )
    return RenderScene(
        scene_id=scene_id,
        unit=unit,
        up_axis=up_axis,
        world_color_srgb=(0.03, 0.032, 0.038),
        world_strength=1.0,
        assets=asset_list,
        camera=camera,
        lights=lights,
        render=render,
    )


__all__ = [
    "ALLOWED_ASSET_SUFFIXES",
    "CAMERA_TYPES",
    "CLIP_END_MAX",
    "CLIP_END_MIN",
    "CLIP_START_MAX",
    "CLIP_START_MIN",
    "DEGENERATE_EPS",
    "ENERGY_MAX",
    "ENGINES",
    "FOCAL_LENGTH_MM_MAX",
    "FOCAL_LENGTH_MM_MIN",
    "FPS_MAX",
    "FPS_MIN",
    "FRAME_MAX",
    "FRAME_MIN",
    "LIGHT_TYPES",
    "MATERIAL_PRESET_IDS",
    "MAX_ASSETS",
    "MAX_LIGHTS",
    "OUTPUT_FORMATS",
    "RESOLUTION_MAX",
    "RESOLUTION_MIN",
    "SAMPLES_MAX",
    "SAMPLES_MIN",
    "SAFE_BASENAME_PATTERN",
    "SAFE_ID_PATTERN",
    "SENSOR_WIDTH_MM_MAX",
    "SENSOR_WIDTH_MM_MIN",
    "UNITS",
    "UP_AXES",
    "CameraSpec",
    "LightSpec",
    "RenderScene",
    "RenderSettings",
    "SceneAsset",
    "make_studio_scene",
    "make_turntable_scene",
    "scene_from_dict",
    "validate_asset_filename",
    "validation_issues",
]
