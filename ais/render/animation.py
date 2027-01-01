"""选项 B 第四棒：动画关键帧与插值引擎（纯数学、确定性、可离线单测）。

本模块只做**纯数学**的动画数据与采样：没有 Blender、没有任何外部调用。

核心概念：
  * :class:`Keyframe` —— 关键帧：帧号（非负整数）、position（场景单位）、
    rotation_deg（XYZ 欧拉角，度）、scale，以及从本关键帧到下一关键帧这一段使用的
    缓动 ``ease``: ``linear`` / ``ease_in`` / ``ease_out`` / ``ease_in_out``。
  * :class:`AnimationTrack` —— 绑定资产 ID 或相机 ID 的关键帧轨道，严格校验帧号
    单调递增、非负、无重复。
  * :func:`evaluate_track` —— 确定性采样：边界钳制（早于首帧取首帧、晚于末帧取末帧），
    段内按 ``ease`` 曲线对 position / rotation_deg / scale 三分量做线性插值。
    旋转按欧拉角分量线性插值（不做最短路径 wrap），因此转台 0°→360° 的整圈是明确的。

缓动曲线（t ∈ [0, 1]，均为单调递增且 f(0)=0、f(1)=1 的二次曲线）：
  * ``linear``      : t
  * ``ease_in``     : t²
  * ``ease_out``    : 1 - (1 - t)²
  * ``ease_in_out`` : t < 0.5 ? 2t² : 1 - (-2t + 2)² / 2

纯数学动画预设生成器：
  * :func:`turntable_animation`      绕 Z 轴 360°×turns 转台旋转（首尾闭环：末帧角 = 首帧 + 360°×turns）
  * :func:`exploded_view_animation`  装配体爆炸图拆解（末帧位移 = unit(direction)×distance，精确匹配；
    可选 ``close_back=True`` 回放合拢）
  * :func:`camera_orbit_animation`   环绕运镜轨道：逐帧采样，整数帧上到 target 的距离恒等于 radius
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from ais.render.errors import RenderError
from ais.render.scene import (
    DEGENERATE_EPS,
    RenderScene,
    Vec3,
    _bounded_float,
    _bounded_int,
    _finite_float,
    _safe_identifier,
    _vec3,
)

EaseMode = Literal["linear", "ease_in", "ease_out", "ease_in_out"]
EASE_MODES: tuple[str, ...] = ("linear", "ease_in", "ease_out", "ease_in_out")

TRACK_TARGETS: tuple[str, ...] = ("asset", "camera")
MAX_TRACK_KEYFRAMES = 20000
MAX_FRAMES = 1_000_000
MAX_TURNS = 100.0
MAX_RADIUS = 1.0e6
ORBIT_ELEVATION_LIMIT_DEG = 89.0


# --------------------------------------------------------------------------- #
# 缓动曲线
# --------------------------------------------------------------------------- #
def apply_ease(t: float, ease: str) -> float:
    """把归一化时间 ``t ∈ [0, 1]`` 按缓动模式映射为进度（越界钳制到 [0, 1]）。"""
    if ease not in EASE_MODES:
        raise RenderError("INVALID_PARAMETER", f"unknown ease {ease!r}; allowed: {list(EASE_MODES)}")
    if not isinstance(t, (int, float)) or isinstance(t, bool) or not math.isfinite(float(t)):
        raise RenderError("INVALID_PARAMETER", "ease input t must be a finite number")
    x = min(1.0, max(0.0, float(t)))
    if ease == "linear":
        return x
    if ease == "ease_in":
        return x * x
    if ease == "ease_out":
        return 1.0 - (1.0 - x) * (1.0 - x)
    # ease_in_out
    if x < 0.5:
        return 2.0 * x * x
    return 1.0 - ((-2.0 * x + 2.0) ** 2) / 2.0


# --------------------------------------------------------------------------- #
# Keyframe / AnimationTrack
# --------------------------------------------------------------------------- #
class Keyframe(BaseModel):
    """单个关键帧。``ease`` 描述从本关键帧到**下一个**关键帧这一段的缓动曲线。"""

    model_config = ConfigDict(extra="forbid")

    frame: int = 0
    position: Vec3 = (0.0, 0.0, 0.0)
    rotation_deg: Vec3 = (0.0, 0.0, 0.0)
    scale: Vec3 = (1.0, 1.0, 1.0)
    ease: EaseMode = "linear"

    @field_validator("frame", mode="before")
    @classmethod
    def _v_frame(cls, v: Any) -> int:
        return _bounded_int(v, "keyframe.frame", 0, MAX_FRAMES)

    @field_validator("position", "rotation_deg", mode="before")
    @classmethod
    def _v_vec(cls, v: Any, info: Any) -> Vec3:
        return _vec3(v, f"keyframe.{info.field_name}")

    @field_validator("scale", mode="before")
    @classmethod
    def _v_scale(cls, v: Any) -> Vec3:
        return _vec3(v, "keyframe.scale", limit=1.0e6, positive=True)


class AnimationTrack(BaseModel):
    """绑定某个资产（``target="asset"``）或相机（``target="camera"``）的关键帧轨道。

    ``track_id`` 缺省为 ``"{target}:{target_id}"``；``keyframes`` 帧号必须严格递增、非负、
    无重复（至少 1 个关键帧）。
    """

    model_config = ConfigDict(extra="forbid")

    track_id: str = ""
    target: Literal["asset", "camera"] = "asset"
    target_id: str
    keyframes: list[Keyframe] = Field(min_length=1, max_length=MAX_TRACK_KEYFRAMES)

    @field_validator("target_id", mode="before")
    @classmethod
    def _v_target_id(cls, v: Any) -> str:
        return _safe_identifier(v, "track.target_id")

    @field_validator("track_id", mode="before")
    @classmethod
    def _v_track_id(cls, v: Any) -> str:
        if v is None or v == "":
            return ""
        if not isinstance(v, str):
            raise PydanticCustomError("invalid_identifier", "track.track_id must be a string")
        return v

    @model_validator(mode="after")
    def _v_keyframes(self) -> "AnimationTrack":
        prev: int | None = None
        for idx, kf in enumerate(self.keyframes):
            if prev is not None:
                if kf.frame == prev:
                    raise PydanticCustomError(
                        "duplicate_keyframe_frame",
                        f"duplicate keyframe frame {kf.frame} at index {idx}",
                    )
                if kf.frame < prev:
                    raise PydanticCustomError(
                        "non_monotonic_keyframes",
                        f"keyframe frames must be strictly increasing ({prev} -> {kf.frame} at index {idx})",
                    )
            prev = kf.frame
        if not self.track_id:
            self.track_id = f"{self.target}:{self.target_id}"
        return self


# --------------------------------------------------------------------------- #
# 采样
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class PoseSample:
    """一次采样得到的位姿（确定性、可 JSON 序列化）。"""

    frame: float
    position: Vec3
    rotation_deg: Vec3
    scale: Vec3

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame": float(self.frame),
            "position": [float(x) for x in self.position],
            "rotation_deg": [float(x) for x in self.rotation_deg],
            "scale": [float(x) for x in self.scale],
        }


def _lerp3(a: Vec3, b: Vec3, t: float) -> Vec3:
    return (
        a[0] + (b[0] - a[0]) * t,
        a[1] + (b[1] - a[1]) * t,
        a[2] + (b[2] - a[2]) * t,
    )


def evaluate_track(track: AnimationTrack, frame: float) -> PoseSample:
    """确定性采样轨道在 ``frame``（可为小数）处的位姿。

    * 早于首关键帧 → 返回首关键帧位姿（边界钳制）；晚于末关键帧 → 返回末关键帧位姿。
    * 段内：``t = (frame - f_i) / (f_{i+1} - f_i)``，进度 ``u = ease(t, k[i].ease)``，
      对 position / rotation_deg / scale 做线性插值。
    """
    if isinstance(frame, bool) or not isinstance(frame, (int, float)):
        raise RenderError("INVALID_PARAMETER", "frame must be a number")
    f = float(frame)
    if not math.isfinite(f):
        raise RenderError("INVALID_PARAMETER", "frame must be finite")

    kfs = track.keyframes
    first = kfs[0]
    last = kfs[-1]
    if f <= first.frame:
        return PoseSample(f, first.position, first.rotation_deg, first.scale)
    if f >= last.frame:
        return PoseSample(f, last.position, last.rotation_deg, last.scale)

    lo, hi = 0, len(kfs) - 1
    # 找到满足 kfs[lo].frame <= f <= kfs[hi].frame 的相邻帧
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if kfs[mid].frame <= f:
            lo = mid
        else:
            hi = mid
    k0, k1 = kfs[lo], kfs[hi]
    t = (f - k0.frame) / float(k1.frame - k0.frame)
    u = apply_ease(t, k0.ease)
    return PoseSample(
        frame=f,
        position=_lerp3(k0.position, k1.position, u),
        rotation_deg=_lerp3(k0.rotation_deg, k1.rotation_deg, u),
        scale=_lerp3(k0.scale, k1.scale, u),
    )


def validate_tracks(tracks: Sequence[AnimationTrack], scene: RenderScene | None = None) -> None:
    """校验轨道集合：同一目标不得有重复轨道；给出场景时绑定目标必须存在。"""
    seen: set[tuple[str, str]] = set()
    for tr in tracks:
        if not isinstance(tr, AnimationTrack):
            raise RenderError("INVALID_ANIMATION", "animation tracks must be AnimationTrack instances")
        key = (tr.target, tr.target_id)
        if key in seen:
            raise RenderError(
                "DUPLICATE_TRACK_TARGET",
                f"more than one track targets {tr.target} {tr.target_id!r}",
            )
        seen.add(key)
        if scene is not None:
            if tr.target == "camera":
                if tr.target_id != scene.camera.id:
                    raise RenderError(
                        "UNKNOWN_ANIMATION_TARGET",
                        f"camera track target {tr.target_id!r} does not match scene camera {scene.camera.id!r}",
                    )
            elif scene.asset_by_id(tr.target_id) is None:
                raise RenderError(
                    "UNKNOWN_ANIMATION_TARGET",
                    f"asset track target {tr.target_id!r} is not in scene assets",
                )


# --------------------------------------------------------------------------- #
# 欧拉角 / look-at（Blender XYZ 欧拉，世界 Z 向上）
# --------------------------------------------------------------------------- #
def _rotation_from_euler_xyz_deg(rot_deg: Vec3) -> tuple[tuple[float, float, float], ...]:
    """R = Rz(z)·Ry(y)·Rx(x)（与 Blender ``rotation_mode='XYZ'`` 一致），返回按行的 3×3 矩阵。"""
    rx, ry, rz = (math.radians(a) for a in rot_deg)
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    return (
        (cz * cy, cz * sy * sx - sz * cx, cz * sy * cx + sz * sx),
        (sz * cy, sz * sy * sx + cz * cx, sz * sy * cx - cz * sx),
        (-sy, cy * sx, cy * cx),
    )


def look_at_euler_xyz_deg(position: Vec3, target: Vec3, up: Vec3 = (0.0, 0.0, 1.0)) -> Vec3:
    """相机 look-at：返回 Blender XYZ 欧拉角（度），使局部 -Z 指向 target、局部 +Y 朝上。"""
    f = (target[0] - position[0], target[1] - position[1], target[2] - position[2])
    flen = math.sqrt(f[0] * f[0] + f[1] * f[1] + f[2] * f[2])
    if flen <= DEGENERATE_EPS:
        raise RenderError("INVALID_PARAMETER", "look_at position and target must differ")
    f = (f[0] / flen, f[1] / flen, f[2] / flen)

    # r = f × up
    r = (
        f[1] * up[2] - f[2] * up[1],
        f[2] * up[0] - f[0] * up[2],
        f[0] * up[1] - f[1] * up[0],
    )
    rlen = math.sqrt(r[0] * r[0] + r[1] * r[1] + r[2] * r[2])
    if rlen <= DEGENERATE_EPS:
        # 视线与 up 平行时的备用 up（数值上仍然确定性）
        alt = (0.0, 1.0, 0.0)
        r = (
            f[1] * alt[2] - f[2] * alt[1],
            f[2] * alt[0] - f[0] * alt[2],
            f[0] * alt[1] - f[1] * alt[0],
        )
        rlen = math.sqrt(r[0] * r[0] + r[1] * r[1] + r[2] * r[2])
        if rlen <= DEGENERATE_EPS:
            raise RenderError("INVALID_PARAMETER", "look_at view direction is degenerate")
    r = (r[0] / rlen, r[1] / rlen, r[2] / rlen)
    # u = r × f
    u = (
        r[1] * f[2] - r[2] * f[1],
        r[2] * f[0] - r[0] * f[2],
        r[0] * f[1] - r[1] * f[0],
    )
    # 旋转矩阵列向量为局部 x=r, y=u, z=-f
    r00, r10, r20 = r[0], r[1], r[2]
    r01, r11, r21 = u[0], u[1], u[2]
    r02, r12, r22 = -f[0], -f[1], -f[2]

    sy = max(-1.0, min(1.0, -r20))
    cy = math.cos(math.asin(sy))
    y = math.asin(sy)
    if abs(cy) > 1e-9:
        x = math.atan2(r21, r22)
        z = math.atan2(r10, r00)
    else:  # 万向锁（实际相机轨道 elevation 限制在 ±89° 内不会走到这里）
        z = 0.0
        if sy > 0.0:
            x = math.atan2(r01, r11)
        else:
            x = math.atan2(-r01, r11)
    return (math.degrees(x), math.degrees(y), math.degrees(z))


# --------------------------------------------------------------------------- #
# 纯数学动画预设生成器
# --------------------------------------------------------------------------- #
def turntable_animation(
    target_id: str,
    frames: int,
    turns: float = 1.0,
    *,
    kind: Literal["asset", "camera"] = "asset",
    start_frame: int = 0,
    position: Vec3 = (0.0, 0.0, 0.0),
    rotation_deg: Vec3 = (0.0, 0.0, 0.0),
    scale: Vec3 = (1.0, 1.0, 1.0),
    ease: EaseMode = "linear",
) -> AnimationTrack:
    """绕 Z 轴 360°×turns 转台动画（对象自身旋转；位置保持基准位姿不变）。

    ``frames`` 为总帧数（>= 2），帧号范围 ``start_frame .. start_frame + frames - 1``。
    末帧角度 = 基准 Z 角 + 360°×turns，整圈（turns 为整数）时首尾位姿闭环（mod 360° 一致）。
    关键帧放在 0 / 25% / 50% / 75% / 100% 位置（帧数很少时逐帧），线性插值精确。
    """
    if isinstance(frames, bool) or not isinstance(frames, int) or frames < 2 or frames > MAX_FRAMES:
        raise RenderError("INVALID_PARAMETER", f"frames must be an integer within [2, {MAX_FRAMES}]")
    if isinstance(start_frame, bool) or not isinstance(start_frame, int) or start_frame < 0:
        raise RenderError("INVALID_PARAMETER", "start_frame must be a non-negative integer")
    if start_frame + frames - 1 > MAX_FRAMES:
        raise RenderError("INVALID_PARAMETER", "animation frame range exceeds the maximum frame number")
    t = _finite_float(turns, "turns")
    if t <= 0.0 or t > MAX_TURNS:
        raise RenderError("INVALID_PARAMETER", f"turns must be within (0, {MAX_TURNS}]")
    if kind not in TRACK_TARGETS:
        raise RenderError("INVALID_PARAMETER", f"kind must be one of {list(TRACK_TARGETS)}")
    base_pos = _vec3(position, "turntable.position")
    base_rot = _vec3(rotation_deg, "turntable.rotation_deg")
    base_scale = _vec3(scale, "turntable.scale", limit=1.0e6, positive=True)

    span = frames - 1
    offsets = sorted({int(round(frac * span)) for frac in (0.0, 0.25, 0.5, 0.75, 1.0)})
    keyframes: list[Keyframe] = []
    for off in offsets:
        angle = 360.0 * t * (off / float(span))
        keyframes.append(
            Keyframe(
                frame=start_frame + off,
                position=base_pos,
                rotation_deg=(base_rot[0], base_rot[1], base_rot[2] + angle),
                scale=base_scale,
                ease=ease,
            )
        )
    return AnimationTrack(track_id="", target=kind, target_id=target_id, keyframes=keyframes)


def _parse_part_entry(item: Any) -> dict[str, Any]:
    """把 ``exploded_view_animation`` 的单个条目规整为 dict（不改动数值）。"""
    if isinstance(item, dict):
        if "asset_id" not in item or "direction" not in item:
            raise RenderError("INVALID_ANIMATION", "exploded_view entry dict requires 'asset_id' and 'direction'")
        out = dict(item)
        unknown = set(out) - {"asset_id", "direction", "distance", "initial_position", "rotation_deg", "scale"}
        if unknown:
            raise RenderError("INVALID_ANIMATION", f"exploded_view entry has unknown keys: {sorted(unknown)}")
        return out
    if isinstance(item, (tuple, list)):
        if len(item) < 2 or len(item) > 4:
            raise RenderError(
                "INVALID_ANIMATION",
                "exploded_view tuple entry must be (asset_id, direction[, distance[, initial_position]])",
            )
        out = {"asset_id": item[0], "direction": item[1]}
        if len(item) >= 3:
            out["distance"] = item[2]
        if len(item) == 4:
            out["initial_position"] = item[3]
        return out
    raise RenderError("INVALID_ANIMATION", "exploded_view entry must be a dict or a tuple")


def exploded_view_animation(
    parts_with_directions: Sequence[Any],
    start_frame: int,
    end_frame: int,
    *,
    distance: float = 1.0,
    ease: EaseMode = "ease_in_out",
    close_back: bool = False,
    scene: RenderScene | None = None,
) -> list[AnimationTrack]:
    """装配体爆炸图拆解动画：每个零件沿 ``direction``（归一化）× ``distance`` 平移。

    ``parts_with_directions`` 条目支持：
      * 元组 ``(asset_id, direction)`` / ``(asset_id, direction, distance)`` /
        ``(asset_id, direction, distance, initial_position)``；
      * dict ``{"asset_id", "direction", ["distance"], ["initial_position"],
        ["rotation_deg"], ["scale"]}``。

    初始位姿：条目显式给出优先；否则若传入 ``scene`` 则取场景资产位姿；否则
    位置 ``(0,0,0)``、旋转 ``(0,0,0)``、缩放 ``(1,1,1)``。
    位移精确匹配：``exploded_position == initial_position + unit(direction) * distance``。
    ``close_back=True`` 时时间线为 起始(合拢) → 中点(完全拆开) → 结束(回放合拢到原位)，
    要求 ``end_frame - start_frame >= 2``。返回与输入同序的 ``AnimationTrack`` 列表。
    """
    if isinstance(start_frame, bool) or not isinstance(start_frame, int) or start_frame < 0:
        raise RenderError("INVALID_PARAMETER", "start_frame must be a non-negative integer")
    if isinstance(end_frame, bool) or not isinstance(end_frame, int) or end_frame > MAX_FRAMES:
        raise RenderError("INVALID_PARAMETER", "end_frame must be a non-negative integer")
    if end_frame <= start_frame:
        raise RenderError("INVALID_PARAMETER", "end_frame must be > start_frame")
    span = end_frame - start_frame
    if close_back and span < 2:
        raise RenderError("INVALID_PARAMETER", "close_back=True requires end_frame - start_frame >= 2")
    default_dist = _finite_float(distance, "distance")
    if default_dist <= 0.0:
        raise RenderError("INVALID_PARAMETER", "distance must be > 0")
    if ease not in EASE_MODES:
        raise RenderError("INVALID_PARAMETER", f"unknown ease {ease!r}; allowed: {list(EASE_MODES)}")

    entries = list(parts_with_directions)
    if not entries:
        raise RenderError("INVALID_ANIMATION", "parts_with_directions must not be empty")

    tracks: list[AnimationTrack] = []
    seen_ids: set[str] = set()
    mid_frame = start_frame + span // 2
    for raw in entries:
        entry = _parse_part_entry(raw)
        asset_id = _safe_identifier(entry["asset_id"], "exploded_view.asset_id")
        if asset_id in seen_ids:
            raise RenderError("INVALID_ANIMATION", f"duplicate asset_id {asset_id!r} in exploded_view parts")
        seen_ids.add(asset_id)

        direction = _vec3(entry["direction"], f"{asset_id}.direction", limit=1.0e6)
        dlen = math.sqrt(direction[0] ** 2 + direction[1] ** 2 + direction[2] ** 2)
        if dlen <= DEGENERATE_EPS:
            raise RenderError("INVALID_ANIMATION", f"direction for asset {asset_id!r} must be non-zero")
        dist = default_dist if "distance" not in entry else _finite_float(entry["distance"], f"{asset_id}.distance")
        if dist <= 0.0:
            raise RenderError("INVALID_ANIMATION", f"distance for asset {asset_id!r} must be > 0")
        disp = (direction[0] / dlen * dist, direction[1] / dlen * dist, direction[2] / dlen * dist)

        base_asset = scene.asset_by_id(asset_id) if scene is not None else None
        if scene is not None and base_asset is None:
            raise RenderError(
                "UNKNOWN_ANIMATION_TARGET",
                f"exploded_view asset {asset_id!r} is not in scene assets",
            )
        if "initial_position" in entry:
            init_pos = _vec3(entry["initial_position"], f"{asset_id}.initial_position")
        elif base_asset is not None:
            init_pos = base_asset.position
        else:
            init_pos = (0.0, 0.0, 0.0)
        if "rotation_deg" in entry:
            rot = _vec3(entry["rotation_deg"], f"{asset_id}.rotation_deg")
        elif base_asset is not None:
            rot = base_asset.rotation_deg
        else:
            rot = (0.0, 0.0, 0.0)
        if "scale" in entry:
            sc = _vec3(entry["scale"], f"{asset_id}.scale", limit=1.0e6, positive=True)
        elif base_asset is not None:
            sc = base_asset.scale
        else:
            sc = (1.0, 1.0, 1.0)

        exploded_pos = (init_pos[0] + disp[0], init_pos[1] + disp[1], init_pos[2] + disp[2])
        if close_back:
            keyframes = [
                Keyframe(frame=start_frame, position=init_pos, rotation_deg=rot, scale=sc, ease=ease),
                Keyframe(frame=mid_frame, position=exploded_pos, rotation_deg=rot, scale=sc, ease=ease),
                Keyframe(frame=end_frame, position=init_pos, rotation_deg=rot, scale=sc, ease="linear"),
            ]
        else:
            keyframes = [
                Keyframe(frame=start_frame, position=init_pos, rotation_deg=rot, scale=sc, ease=ease),
                Keyframe(frame=end_frame, position=exploded_pos, rotation_deg=rot, scale=sc, ease="linear"),
            ]
        tracks.append(AnimationTrack(track_id="", target="asset", target_id=asset_id, keyframes=keyframes))
    return tracks


def camera_orbit_animation(
    target: Vec3,
    radius: float,
    elevation_deg: float,
    frames: int,
    *,
    camera_id: str = "camera_main",
    start_frame: int = 0,
    turns: float = 1.0,
    start_azimuth_deg: float = 0.0,
) -> AnimationTrack:
    """环绕运镜轨道：相机在 ``target`` 周围半径 ``radius``、仰角 ``elevation_deg`` 的圆上逐帧采样。

    方位角 ``θ_i = start_azimuth + 360° × turns × i / (frames - 1)``；
    位置 ``P_i = target + radius·(cosφ·cosθ, cosφ·sinθ, sinφ)``，φ 为仰角弧度；
    旋转为 look-at 欧拉角（局部 -Z 指向 target、局部 +Y 朝上）。

    **逐帧关键帧**保证每个整数帧的采样点到 target 的距离精确等于 ``radius``（浮点误差 ~1e-15，
    远小于 1e-6 验收门槛）；小数帧采用逐分量线性插值（弦近似），本模块如实写明。
    """
    tgt = _vec3(target, "camera_orbit.target")
    r = _finite_float(radius, "camera_orbit.radius")
    if r <= 0.0 or r > MAX_RADIUS:
        raise RenderError("INVALID_PARAMETER", f"radius must be within (0, {MAX_RADIUS}]")
    elev = _finite_float(elevation_deg, "camera_orbit.elevation_deg")
    if elev < -ORBIT_ELEVATION_LIMIT_DEG or elev > ORBIT_ELEVATION_LIMIT_DEG:
        raise RenderError(
            "INVALID_PARAMETER",
            f"elevation_deg must be within [-{ORBIT_ELEVATION_LIMIT_DEG}, {ORBIT_ELEVATION_LIMIT_DEG}]",
        )
    if isinstance(frames, bool) or not isinstance(frames, int) or frames < 2 or frames > MAX_FRAMES:
        raise RenderError("INVALID_PARAMETER", f"frames must be an integer within [2, {MAX_FRAMES}]")
    if isinstance(start_frame, bool) or not isinstance(start_frame, int) or start_frame < 0:
        raise RenderError("INVALID_PARAMETER", "start_frame must be a non-negative integer")
    if start_frame + frames - 1 > MAX_FRAMES:
        raise RenderError("INVALID_PARAMETER", "animation frame range exceeds the maximum frame number")
    turns_f = _finite_float(turns, "camera_orbit.turns")
    if abs(turns_f) > MAX_TURNS:
        raise RenderError("INVALID_PARAMETER", f"turns magnitude must be <= {MAX_TURNS}")
    az0 = _finite_float(start_azimuth_deg, "camera_orbit.start_azimuth_deg")

    phi = math.radians(elev)
    cos_phi, sin_phi = math.cos(phi), math.sin(phi)
    span = frames - 1
    keyframes: list[Keyframe] = []
    for i in range(frames):
        az = math.radians(az0 + 360.0 * turns_f * (i / float(span)))
        pos: Vec3 = (
            tgt[0] + r * cos_phi * math.cos(az),
            tgt[1] + r * cos_phi * math.sin(az),
            tgt[2] + r * sin_phi,
        )
        rot = look_at_euler_xyz_deg(pos, tgt)
        keyframes.append(
            Keyframe(
                frame=start_frame + i,
                position=pos,
                rotation_deg=rot,
                scale=(1.0, 1.0, 1.0),
                ease="linear",
            )
        )
    return AnimationTrack(track_id="", target="camera", target_id=camera_id, keyframes=keyframes)


# --------------------------------------------------------------------------- #
# 采样摘要（给 plan 响应 / 清单用）
# --------------------------------------------------------------------------- #
def summarize_tracks(tracks: Sequence[AnimationTrack], max_samples: int = 5) -> list[dict[str, Any]]:
    """对每条轨道在首尾（及等距中间帧）采样，输出可 JSON 序列化的摘要。"""
    if isinstance(max_samples, bool) or not isinstance(max_samples, int) or max_samples < 2:
        raise RenderError("INVALID_PARAMETER", "max_samples must be an integer >= 2")
    out: list[dict[str, Any]] = []
    for tr in tracks:
        f0 = tr.keyframes[0].frame
        f1 = tr.keyframes[-1].frame
        span = f1 - f0
        if span == 0:
            sample_frames = [f0]
        elif span + 1 <= max_samples:
            sample_frames = list(range(f0, f1 + 1))
        else:
            picked = {int(round(f0 + span * (k / float(max_samples - 1)))) for k in range(max_samples)}
            sample_frames = sorted(picked)
        samples = [evaluate_track(tr, f).to_dict() for f in sample_frames]
        out.append(
            {
                "track_id": tr.track_id,
                "target": tr.target,
                "target_id": tr.target_id,
                "keyframe_count": len(tr.keyframes),
                "frame_start": f0,
                "frame_end": f1,
                "samples": samples,
            }
        )
    return out


__all__ = [
    "EASE_MODES",
    "EaseMode",
    "MAX_FRAMES",
    "MAX_TRACK_KEYFRAMES",
    "ORBIT_ELEVATION_LIMIT_DEG",
    "TRACK_TARGETS",
    "AnimationTrack",
    "Keyframe",
    "PoseSample",
    "apply_ease",
    "camera_orbit_animation",
    "evaluate_track",
    "exploded_view_animation",
    "look_at_euler_xyz_deg",
    "summarize_tracks",
    "turntable_animation",
    "validate_tracks",
]
