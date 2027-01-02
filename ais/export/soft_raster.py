"""D3 导出补齐：零新依赖的软件光栅渲染器（numpy z-buffer + 平面着色）。

把真实三角网格（由 ``ais.export.geometry_io.load_mesh_arrays`` 从 STEP B-rep 三角化或
STL 网格读入）按给定方位角 / 俯仰角做**正交投影**，逐三角面光栅化进深度缓冲
（z-buffer）并做 Lambert 漫反射 + Blinn-Phong 高光着色，输出 RGB ``uint8`` 像素数组。

这不是「假图」：每个像素都来自真实三角面的可见性求解与真实法线光照；像素若被遮挡
不会绘制。本模块不依赖任何外部渲染器 / GPU / 网络，只用仓内既有 ``numpy``；
PNG/JPG 编码由 ``ais.export.media_and_native`` 通过 Pillow 完成。

坐标约定：输入顶点单位 mm、CAD 右手 Z-up；相机方向由 ``azimuth_deg``（绕 Z 轴，从 +X
起逆时针）与 ``elevation_deg``（从 XY 平面向上抬升）决定；输出图像 ``y`` 轴向下。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

RENDERER_ID = "ais.export.soft_raster.v1"
RENDERER_DESCRIPTION = (
    "orthographic projection + per-pixel z-buffer rasterizer + flat Lambert/Blinn-Phong "
    "shading (numpy; no external renderer, no GPU)"
)

DEFAULT_AZIMUTH_DEG = 35.0
DEFAULT_ELEVATION_DEG = 25.0
DEFAULT_BACKGROUND_HEX = "#F3F5F8"
DEFAULT_MATERIAL_HEX = "#8FA3B8"

#: 反照率 / 光照参数（固定常量以保证同输入字节级确定性）。
AMBIENT = 0.26
KEY_DIFFUSE = 0.66
FILL_DIFFUSE = 0.18
SPECULAR_STRENGTH = 0.22
SPECULAR_SHININESS = 36.0


class RasterError(ValueError):
    """软件光栅渲染的结构化错误（非法尺寸 / 角度 / 颜色 / 空网格）。"""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details)


@dataclass(frozen=True)
class RasterCamera:
    azimuth_deg: float = DEFAULT_AZIMUTH_DEG
    elevation_deg: float = DEFAULT_ELEVATION_DEG
    width: int = 900
    height: int = 675
    margin_frac: float = 0.08


def parse_hex_color(value: str | None, *, field: str = "color", default: str = "#808080") -> tuple[int, int, int]:
    """解析 ``#RRGGBB`` 颜色（fail-closed：格式不对即抛 :class:`RasterError`）。"""
    text = default if value is None else value
    if not isinstance(text, str):
        raise RasterError("INVALID_PARAMETER", f"{field} must be a #RRGGBB hex string")
    s = text.strip()
    if len(s) != 7 or not s.startswith("#"):
        raise RasterError("INVALID_PARAMETER", f"{field} must be a #RRGGBB hex string, got {s[:16]!r}")
    try:
        r = int(s[1:3], 16)
        g = int(s[3:5], 16)
        b = int(s[5:7], 16)
    except ValueError:
        raise RasterError("INVALID_PARAMETER", f"{field} must be a #RRGGBB hex string, got {s[:16]!r}") from None
    return (r, g, b)


def validate_camera(
    width: Any,
    height: Any,
    azimuth_deg: Any,
    elevation_deg: Any,
    *,
    min_dim: int = 64,
    max_dim: int = 2048,
) -> RasterCamera:
    """校验分辨率与相机角度（返回 :class:`RasterCamera`）。"""
    for name, val in (("width", width), ("height", height)):
        if isinstance(val, bool) or not isinstance(val, int):
            raise RasterError("INVALID_PARAMETER", f"{name} must be an integer pixel size")
        if val < min_dim or val > max_dim:
            raise RasterError("INVALID_PARAMETER", f"{name} must be within [{min_dim}, {max_dim}], got {val}")
    for name, val in (("azimuth_deg", azimuth_deg), ("elevation_deg", elevation_deg)):
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise RasterError("INVALID_PARAMETER", f"{name} must be a number in degrees")
        if not math.isfinite(float(val)):
            raise RasterError("INVALID_PARAMETER", f"{name} must be finite")
    if abs(float(azimuth_deg)) > 3600.0:
        raise RasterError("INVALID_PARAMETER", "azimuth_deg must be within [-3600, 3600]")
    if abs(float(elevation_deg)) >= 89.5:
        raise RasterError("INVALID_PARAMETER", "elevation_deg must be within (-89.5, 89.5) to avoid a degenerate view")
    return RasterCamera(
        azimuth_deg=float(azimuth_deg),
        elevation_deg=float(elevation_deg),
        width=int(width),
        height=int(height),
    )


def _camera_basis(azimuth_deg: float, elevation_deg: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """返回世界坐标系下的 ``(right, up, view_dir)`` 单位向量；``view_dir`` 指向相机。"""
    az = math.radians(azimuth_deg)
    el = math.radians(elevation_deg)
    view_dir = np.array(
        [math.cos(el) * math.cos(az), math.cos(el) * math.sin(az), math.sin(el)],
        dtype=np.float64,
    )
    world_up = np.array([0.0, 0.0, 1.0], dtype=np.float64)
    right = np.cross(world_up, view_dir)
    rn = float(np.linalg.norm(right))
    if rn < 1e-9:  # pragma: no cover - guarded by elevation limit
        right = np.array([1.0, 0.0, 0.0], dtype=np.float64)
    else:
        right = right / rn
    up = np.cross(view_dir, right)
    up = up / max(float(np.linalg.norm(up)), 1e-12)
    return right, up, view_dir


def _face_colors(
    unit_normals: np.ndarray,
    view_dir: np.ndarray,
    right: np.ndarray,
    up: np.ndarray,
    base_rgb: tuple[int, int, int],
) -> np.ndarray:
    """按面法线计算 Lambert + Blinn-Phong 颜色（float RGB 0..255），仅依赖世界向量。"""
    n = np.asarray(unit_normals, dtype=np.float64)
    # 双面着色：把法线翻到朝向相机一侧（网格绕序不一致时仍然正确受光）
    facing = n @ view_dir
    n_view = np.where(facing[:, None] < 0.0, -n, n)

    key = view_dir * 0.85 + up * 0.55 - right * 0.35
    key = key / float(np.linalg.norm(key))
    fill = view_dir * 0.55 - right * 0.75 + up * 0.25
    fill = fill / float(np.linalg.norm(fill))

    d_key = np.clip(n_view @ key, 0.0, None)
    d_fill = np.clip(n_view @ fill, 0.0, None)

    half = key + view_dir
    half = half / float(np.linalg.norm(half))
    spec = np.clip(n_view @ half, 0.0, None) ** SPECULAR_SHININESS * SPECULAR_STRENGTH

    intensity = AMBIENT + KEY_DIFFUSE * d_key + FILL_DIFFUSE * d_fill
    base = np.asarray(base_rgb, dtype=np.float64) / 255.0
    rgb = base[None, :] * intensity[:, None] + spec[:, None]
    return np.clip(rgb * 255.0, 0.0, 255.0)


def rasterize_mesh(
    vertices_mm: np.ndarray,
    faces: np.ndarray,
    unit_normals: np.ndarray,
    *,
    camera: RasterCamera | None = None,
    background_hex: str = DEFAULT_BACKGROUND_HEX,
    material_hex: str = DEFAULT_MATERIAL_HEX,
    supersample: int = 1,
) -> tuple[np.ndarray, dict[str, Any]]:
    """把三角网格软件光栅渲染为 ``(H, W, 3) uint8`` RGB 数组 + 真实统计摘要。

    ``supersample`` 取 1 或 2：2 时先在 2× 分辨率光栅化再 2×2 box 降采样（抗锯齿）。
    """
    cam = camera or RasterCamera()
    if supersample not in (1, 2):
        raise RasterError("INVALID_PARAMETER", "supersample must be 1 or 2")
    bg = parse_hex_color(background_hex, field="background", default=DEFAULT_BACKGROUND_HEX)
    base_rgb = parse_hex_color(material_hex, field="material_color", default=DEFAULT_MATERIAL_HEX)

    v = np.asarray(vertices_mm, dtype=np.float64)
    f = np.asarray(faces, dtype=np.int64)
    n = np.asarray(unit_normals, dtype=np.float64)
    if v.ndim != 2 or v.shape[1] != 3 or f.ndim != 2 or f.shape[1] != 3 or n.shape != f.shape:
        raise RasterError("INVALID_MESH", "vertices must be (N,3), faces (M,3), normals (M,3)")
    if v.shape[0] == 0 or f.shape[0] == 0:
        raise RasterError("EMPTY_MESH", "cannot render a mesh with zero vertices or faces")

    ss = int(supersample)
    w = cam.width * ss
    h = cam.height * ss
    right, up, view_dir = _camera_basis(cam.azimuth_deg, cam.elevation_deg)

    center = (v.min(axis=0) + v.max(axis=0)) / 2.0
    p = v - center[None, :]
    xv = p @ right
    yv = p @ up
    zv = p @ view_dir  # 越大越靠近相机

    span_x = float(xv.max() - xv.min())
    span_y = float(yv.max() - yv.min())
    usable_w = w * (1.0 - 2.0 * cam.margin_frac)
    usable_h = h * (1.0 - 2.0 * cam.margin_frac)
    sx = usable_w / max(span_x, 1e-9)
    sy = usable_h / max(span_y, 1e-9)
    scale = min(sx, sy)
    if not math.isfinite(scale) or scale <= 0.0:
        raise RasterError("INVALID_MESH", "degenerate projected bounds; cannot fit mesh into view")

    px = xv * scale + w / 2.0
    py = h / 2.0 - yv * scale

    colors = _face_colors(n, view_dir, right, up, base_rgb).astype(np.float64)

    img = np.empty((h, w, 3), dtype=np.float64)
    img[:] = np.asarray(bg, dtype=np.float64)
    zbuf = np.full((h, w), -np.inf, dtype=np.float64)

    fx = px[f]  # (M, 3)
    fy = py[f]
    fz = zv[f]

    rendered_faces = 0
    for i in range(f.shape[0]):
        x0, x1, x2 = float(fx[i, 0]), float(fx[i, 1]), float(fx[i, 2])
        y0, y1, y2 = float(fy[i, 0]), float(fy[i, 1]), float(fy[i, 2])
        minx = max(int(math.floor(min(x0, x1, x2))), 0)
        maxx = min(int(math.ceil(max(x0, x1, x2))), w - 1)
        miny = max(int(math.floor(min(y0, y1, y2))), 0)
        maxy = min(int(math.ceil(max(y0, y1, y2))), h - 1)
        if minx > maxx or miny > maxy:
            continue
        den = (y1 - y2) * (x0 - x2) + (x2 - x1) * (y0 - y2)
        if abs(den) < 1e-12:
            continue
        gx = np.arange(minx, maxx + 1, dtype=np.float64) + 0.5
        gy = np.arange(miny, maxy + 1, dtype=np.float64) + 0.5
        X, Y = np.meshgrid(gx, gy)
        w0 = ((y1 - y2) * (X - x2) + (x2 - x1) * (Y - y2)) / den
        w1 = ((y2 - y0) * (X - x2) + (x0 - x2) * (Y - y2)) / den
        w2 = 1.0 - w0 - w1
        inside = (w0 >= -1e-7) & (w1 >= -1e-7) & (w2 >= -1e-7)
        if not inside.any():
            continue
        depth = w0 * fz[i, 0] + w1 * fz[i, 1] + w2 * fz[i, 2]
        sub_z = zbuf[miny : maxy + 1, minx : maxx + 1]
        mask = inside & (depth > sub_z)
        if not mask.any():
            continue
        rendered_faces += 1
        sub_z[mask] = depth[mask]
        img[miny : maxy + 1, minx : maxx + 1][mask] = colors[i]

    out = img
    if ss > 1:
        out = img.reshape(cam.height, ss, cam.width, ss, 3).mean(axis=(1, 3))

    rgb = np.clip(np.rint(out), 0, 255).astype(np.uint8)
    bg_arr = np.asarray(bg, dtype=np.uint8)
    covered = np.any(rgb != bg_arr[None, None, :], axis=2)
    coverage = float(covered.mean()) if covered.size else 0.0
    lum = rgb.astype(np.float64) @ np.array([0.299, 0.587, 0.114])
    pixel_std = float(lum.std())
    # 唯一颜色数（按行打包后去重；整图只可能是少量颜色）
    packed = (
        rgb[:, :, 0].astype(np.uint32) << 16 | rgb[:, :, 1].astype(np.uint32) << 8 | rgb[:, :, 2].astype(np.uint32)
    )
    unique_colors = int(np.unique(packed).size)

    ys, xs = np.nonzero(covered)
    if xs.size:
        bbox_px = [int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())]
        centroid_px = [float(xs.mean()), float(ys.mean())]
    else:  # pragma: no cover - defensive
        bbox_px = [0, 0, 0, 0]
        centroid_px = [0.0, 0.0]

    stats: dict[str, Any] = {
        "renderer": RENDERER_ID,
        "renderer_description": RENDERER_DESCRIPTION,
        "width": cam.width,
        "height": cam.height,
        "supersample": ss,
        "azimuth_deg": cam.azimuth_deg,
        "elevation_deg": cam.elevation_deg,
        "projection": "orthographic",
        "background": "#%02X%02X%02X" % bg,
        "material_color": "#%02X%02X%02X" % base_rgb,
        "scene_bbox_mm": [float(x) for x in (v.max(axis=0) - v.min(axis=0))],
        "triangles_total": int(f.shape[0]),
        "triangles_drawn": int(rendered_faces),
        "coverage_fraction": round(coverage, 6),
        "unique_colors": unique_colors,
        "pixel_luminance_std": round(pixel_std, 4),
        "content_bbox_px": bbox_px,
        "content_centroid_px": [round(c, 2) for c in centroid_px],
    }
    return rgb, stats


__all__ = [
    "AMBIENT",
    "DEFAULT_AZIMUTH_DEG",
    "DEFAULT_BACKGROUND_HEX",
    "DEFAULT_ELEVATION_DEG",
    "DEFAULT_MATERIAL_HEX",
    "RENDERER_DESCRIPTION",
    "RENDERER_ID",
    "RasterCamera",
    "RasterError",
    "parse_hex_color",
    "rasterize_mesh",
    "validate_camera",
]
