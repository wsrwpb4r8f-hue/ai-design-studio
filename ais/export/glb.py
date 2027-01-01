"""GLB（glTF 2.0 Binary）3D 导出：真实 STEP / STL 几何 → 规范二进制 glTF。

设计边界（诚实、零假几何）：
  * **几何只来自真实输入**：``.step/.stp`` 用 ``build123d.import_step`` 读入后
    ``Shape.tessellate(linear, angular)`` 三角化；``.stl`` 用 ``trimesh`` 读网格。
    缺文件 / 空文件 / 损坏输入 / 空网格 / 非法网格一律抛结构化 ``GlbExportError``，
    **绝不输出假立方体**；
  * **写入器为纯 stdlib**（``struct`` + ``json`` + ``numpy``），零新依赖；严格遵守
    glTF 2.0 Binary 布局：
      - 12 字节头：``magic=0x46546C67('glTF')`` / ``version=2`` / 总 ``length``；
      - chunk 0：``JSON`` (``0x4E4F534A``)，4 字节对齐，尾部用空格 ``0x20`` 补齐；
      - chunk 1：``BIN\\0`` (``0x004E4942``)，4 字节对齐，尾部用零 ``0x00`` 补齐；
      - ``buffers[0]`` 无 ``uri``，指向 BIN chunk；``buffers[0].byteLength`` 为未补齐长度；
      - ``POSITION`` 访问器带精确 ``min/max``（float32 实际数据的极值）；
      - 三角面用 ``indices`` 索引，≤65535 顶点用 ``UNSIGNED_SHORT(5123)``，否则
        ``UNSIGNED_INT(5125)``；
  * **着色**：CAD 平面/圆柱分面网格用平面法线（每个三角面按右手定则 ``(v1-v0)×(v2-v0)``
    的单位法线，朝向与 OCCT/STL 一致，已验证 P01/P02/P03 有向体积为正），顶点按
    ``(float32 位置, float32 法线)`` 去重后建索引；零面积 / 退化三角形被丢弃并如实计数；
  * **单位**：CAD 源几何按 mm 计；glTF 2.0 规范约定长度单位为米，默认
    ``unit_scale=0.001``（mm → m）；``unit_scale=1.0`` 可保留 mm。元数据
    ``asset.extras`` 诚实写明源单位、编码单位、缩放系数与两套包围盒（源 mm / 输出 glTF）；
  * **轴向**：默认保持 CAD 右手 Z-up 坐标系不变（``up_axis="Z"``），并在 ``asset.extras``
    写明；``up_axis="Y"`` 时做纯旋转 ``(x, y, z) -> (x, z, -y)``（det=+1，适配 glTF 惯例
    +Y up），包围盒按输出帧如实记录；
  * **材质**：可选 PBR ``metallicRoughness`` 预设（见 ``MATERIAL_PRESETS``），
    ``baseColorFactor`` 用**线性** RGB（glTF 规范口径），金属 F0 取自公开 PBR 参考表
    （AltFTool / physicallybased.info / Filament 的 F0 与 sRGB 表），粗糙度取参考表
    典型作者区间内的机加工/常见表面值，逐条写明来源与假设——不是瞎编也不是实测证书。
"""

from __future__ import annotations

import hashlib
import json
import math
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from ais import __version__

# --------------------------------------------------------------------------- #
# glTF 2.0 Binary 常量
# --------------------------------------------------------------------------- #
GLB_MAGIC = 0x46546C67  # 'glTF' little-endian
GLB_VERSION = 2
CHUNK_TYPE_JSON = 0x4E4F534A  # 'JSON'
CHUNK_TYPE_BIN = 0x004E4942  # 'BIN\0'
GLB_HEADER_BYTES = 12
CHUNK_HEADER_BYTES = 8
GLB_MEDIA_TYPE = "model/gltf-binary"

COMPONENT_FLOAT = 5126
COMPONENT_UNSIGNED_SHORT = 5123
COMPONENT_UNSIGNED_INT = 5125
TARGET_ARRAY_BUFFER = 34962
TARGET_ELEMENT_ARRAY_BUFFER = 34963
MODE_TRIANGLES = 4
INDEX_COMPONENT_MAX_USHORT = 65535

GENERATOR = f"AI Design Studio {__version__} (ais.export.glb)"
EXTRAS_SCHEMA = "ais.glb-export.extras/1.0"

#: 默认单位缩放：CAD mm → glTF 规范 m。
DEFAULT_UNIT_SCALE = 0.001
#: 默认导出材质预设。
DEFAULT_MATERIAL = "aluminum_6061"
#: STEP 三角化默认容差（线性 mm / 角度 rad）。实测 P03（Ø120 圆盘）在该组默认值下
#: 包围盒误差 0.000 mm；沙箱 STL 默认 0.2 rad 时 P03 误差 0.075 mm，这里收紧到 0.15 rad。
DEFAULT_LINEAR_TOLERANCE_MM = 0.05
DEFAULT_ANGULAR_TOLERANCE_RAD = 0.15

MIN_LINEAR_TOLERANCE_MM = 1e-4
MAX_LINEAR_TOLERANCE_MM = 5.0
MIN_ANGULAR_TOLERANCE_RAD = 0.01
MAX_ANGULAR_TOLERANCE_RAD = 1.0
MIN_UNIT_SCALE = 1e-9
MAX_UNIT_SCALE = 1e9

#: 防御性上限（本地服务防一次性 OOM；超过即结构化报错，不勉强导出）。
MAX_SOURCE_BYTES = 200 * 1024 * 1024
MAX_TRIANGLES = 2_000_000
MAX_VERTICES = 6_000_000

_UP_AXIS_CHOICES = ("Z", "Y")
_UNIT_LABELS = ((0.001, "m"), (1.0, "mm"))


# --------------------------------------------------------------------------- #
# 结构化错误
# --------------------------------------------------------------------------- #
class GlbExportError(ValueError):
    """GLB 导出的结构化失败：``code`` 为稳定错误码，``message`` 绝不包含本机目录路径。"""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details: dict[str, Any] = {k: v for k, v in details.items() if v is not None}

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            out["details"] = dict(self.details)
        return out


# --------------------------------------------------------------------------- #
# sRGB <-> linear 转换（IEC 61966-2-1）
# --------------------------------------------------------------------------- #
def srgb_to_linear(c: float) -> float:
    """单通道 sRGB [0,1] → 线性 [0,1]。"""
    c = float(c)
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def linear_to_srgb(c: float) -> float:
    """单通道线性 [0,1] → sRGB [0,1]。"""
    c = float(c)
    return 12.92 * c if c <= 0.0031308 else 1.055 * (c ** (1.0 / 2.4)) - 0.055


def _srgb8_to_linear(rgb8: Sequence[int]) -> tuple[float, float, float]:
    return tuple(round(srgb_to_linear(v / 255.0), 6) for v in rgb8)  # type: ignore[return-value]


def _linear_to_srgb8(rgb_lin: Sequence[float]) -> tuple[int, int, int]:
    return tuple(int(round(min(1.0, max(0.0, linear_to_srgb(v))) * 255.0)) for v in rgb_lin)  # type: ignore[return-value]


# --------------------------------------------------------------------------- #
# PBR 材质预设（glTF metallicRoughness）
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class PbrMaterialPreset:
    """PBR ``metallicRoughness`` 预设。

    ``base_color_linear`` 是 glTF ``baseColorFactor`` 使用的**线性** RGB，也是金属的
    法向入射反射率 F0。``material_library_id`` 对应 ``ais.engineering.materials`` 的
    材料 id（本模块只借用其材料身份，不读密度）。
    """

    id: str
    label: str
    material_library_id: str | None
    base_color_linear: tuple[float, float, float]
    metallic: float
    roughness: float
    roughness_typical_range: tuple[float, float]
    reference: str
    note: str

    @property
    def base_color_srgb_8bit(self) -> tuple[int, int, int]:
        return _linear_to_srgb8(self.base_color_linear)

    @property
    def base_color_factor(self) -> list[float]:
        r, g, b = self.base_color_linear
        return [float(r), float(g), float(b), 1.0]

    def to_metadata(self) -> dict[str, Any]:
        return {
            "preset": self.id,
            "label": self.label,
            "material_library_id": self.material_library_id,
            "metallic": float(self.metallic),
            "roughness": float(self.roughness),
            "roughness_typical_range": [float(self.roughness_typical_range[0]), float(self.roughness_typical_range[1])],
            "base_color_linear": [float(x) for x in self.base_color_linear],
            "base_color_srgb_8bit": list(self.base_color_srgb_8bit),
            "reference": self.reference,
            "note": self.note,
        }

    def to_gltf_material(self) -> dict[str, Any]:
        return {
            "name": self.id,
            "pbrMetallicRoughness": {
                "baseColorFactor": self.base_color_factor,
                "metallicFactor": float(self.metallic),
                "roughnessFactor": float(self.roughness),
            },
            "doubleSided": False,
            "extras": {
                "label": self.label,
                "material_library_id": self.material_library_id,
                "roughness_typical_range": [float(self.roughness_typical_range[0]), float(self.roughness_typical_range[1])],
                "base_color_srgb_8bit": list(self.base_color_srgb_8bit),
                "reference": self.reference,
                "note": self.note,
            },
        }


_REF_METALS = (
    "PBR 金属 F0 参考表（线性 RGB）：AltFTool PBR Values Cheatsheet 与 "
    "physicallybased.info（金属 F0 = baseColor）、Google Filament Material Properties "
    "（sRGB 8-bit 金属样表）；粗糙度取参考表 / Filament 给出的典型作者区间内的常见表面值"
)

MATERIAL_PRESETS: dict[str, PbrMaterialPreset] = {
    "aluminum_6061": PbrMaterialPreset(
        id="aluminum_6061",
        label="6061 铝合金（机加工，哑光金属）",
        material_library_id="aluminum_6061_t6",
        base_color_linear=(0.913, 0.921, 0.925),
        metallic=1.0,
        roughness=0.35,
        roughness_typical_range=(0.20, 0.50),
        reference=(
            _REF_METALS
            + "；Al F0 线性 0.913/0.921/0.925（AltFTool Aluminium；Filament 8-bit sRGB 244,245,245 换算一致）"
        ),
        note="6061-T6 属铝合金，F0 取纯铝参考值口径；机加工 + 自然氧化面粗糙度取区间内 0.35（非实测）。",
    ),
    "steel_304": PbrMaterialPreset(
        id="steel_304",
        label="304 不锈钢（拉丝/机加工）",
        material_library_id="steel_304",
        base_color_linear=(0.669, 0.639, 0.598),
        metallic=1.0,
        roughness=0.30,
        roughness_typical_range=(0.20, 0.50),
        reference=(
            _REF_METALS
            + "；Stainless Steel F0 线性 0.669/0.639/0.598（physicallybased.info Stainless Steel，密度 8000 kg/m³ 与 304 口径一致）"
        ),
        note="拉丝/机加工 304 面粗糙度取 0.30（区间 0.20–0.50；镜面抛光可到 0.1 以下，不在默认预设内）。",
    ),
    "steel_q235": PbrMaterialPreset(
        id="steel_q235",
        label="Q235 碳素结构钢（热轧原面）",
        material_library_id="steel_q235",
        base_color_linear=(0.560, 0.570, 0.580),
        metallic=1.0,
        roughness=0.55,
        roughness_typical_range=(0.30, 0.60),
        reference=(
            _REF_METALS
            + "；Iron F0 线性 0.560/0.570/0.580（AltFTool Iron；Filament Iron sRGB 0.77,0.78,0.78 换算一致）；"
            "steel 作者粗糙度参考 0.25–0.6"
        ),
        note="Q235 无公开逐牌号 F0，取碳钢/铁 F0 口径；热轧未涂装原面粗糙度取 0.55（区间 0.30–0.60，非实测）。",
    ),
    "brass_c360": PbrMaterialPreset(
        id="brass_c360",
        label="C360 易切削黄铜（机加工）",
        material_library_id="brass_c360",
        base_color_linear=(0.910, 0.778, 0.423),
        metallic=1.0,
        roughness=0.25,
        roughness_typical_range=(0.05, 0.40),
        reference=(
            _REF_METALS
            + "；Brass F0 线性 0.910/0.778/0.423（physicallybased.info Brass；Filament Brass 8-bit sRGB 244,228,173 换算 ≈0.90/0.77/0.42）"
        ),
        note="C360 属黄铜合金，F0 取黄铜参考值口径；车削/铣削面粗糙度取 0.25（区间 0.05–0.40，非实测）。",
    ),
    "titanium_gr5": PbrMaterialPreset(
        id="titanium_gr5",
        label="TC4 / Ti-6Al-4V 钛合金（Gr5，机加工）",
        material_library_id="titanium_gr5",
        base_color_linear=(0.542, 0.497, 0.449),
        metallic=1.0,
        roughness=0.40,
        roughness_typical_range=(0.30, 0.50),
        reference=(
            _REF_METALS
            + "；Titanium F0 线性 0.542/0.497/0.449（AltFTool Titanium；Filament 8-bit sRGB 206,200,194 换算一致）"
        ),
        note="Ti-6Al-4V 属钛合金，F0 取纯钛参考值口径；机加工面粗糙度取 0.40（区间 0.30–0.50，非实测）。",
    ),
    "pla_matte": PbrMaterialPreset(
        id="pla_matte",
        label="PLA（FDM 3D 打印，本色哑光）",
        material_library_id="pla",
        base_color_linear=_srgb8_to_linear((235, 232, 222)),
        metallic=0.0,
        roughness=0.85,
        roughness_typical_range=(0.80, 0.90),
        reference=(
            "非金属 dielectric（Filament：metallic 必须为 0 或 1；非金属 baseColor sRGB 常见范围 0.04–0.94）；"
            "baseColor 为 PLA 本色乳白的产品配色示意（sRGB 8-bit 235,232,222），不是光学实测；"
            "FDM 层纹哑光面粗糙度取 0.85（典型高粗糙度区间 0.80–0.90）"
        ),
        note="PLA 颜色随色母/线材变化，此预设只给「本色哑光」示意色；metallicFactor 显式写 0.0（glTF 缺省为 1.0）。",
    ),
}

#: 兼容 ``ais.engineering.materials`` 的 id 与常见简称（与预设 id 不同者）。
MATERIAL_ALIASES: dict[str, str] = {
    "aluminum_6061_t6": "aluminum_6061",
    "aluminum": "aluminum_6061",
    "brass": "brass_c360",
    "titanium": "titanium_gr5",
    "pla": "pla_matte",
}


def resolve_material(name: str | None) -> PbrMaterialPreset:
    """按预设 id（或材料库 id 别名）解析 PBR 预设；未知 → ``UNKNOWN_MATERIAL``。"""
    if name is None:
        return MATERIAL_PRESETS[DEFAULT_MATERIAL]
    if not isinstance(name, str) or not name.strip():
        raise GlbExportError("UNKNOWN_MATERIAL", "material must be a non-empty preset id")
    key = name.strip().lower()
    key = MATERIAL_ALIASES.get(key, key)
    preset = MATERIAL_PRESETS.get(key)
    if preset is None:
        shown = name.strip()[:60]
        raise GlbExportError(
            "UNKNOWN_MATERIAL",
            f"unknown material preset {shown!r}; available: {sorted(MATERIAL_PRESETS)}",
            available=sorted(MATERIAL_PRESETS),
        )
    return preset


# --------------------------------------------------------------------------- #
# 参数校验
# --------------------------------------------------------------------------- #
def _unit_label(unit_scale: float) -> str:
    for scale, label in _UNIT_LABELS:
        if math.isclose(unit_scale, scale, rel_tol=1e-12, abs_tol=0.0):
            return label
    return "custom"


def _validate_unit_scale(unit_scale: Any) -> float:
    if isinstance(unit_scale, bool) or not isinstance(unit_scale, (int, float)):
        raise GlbExportError("INVALID_PARAMETER", "unit_scale must be a finite positive number")
    value = float(unit_scale)
    if not math.isfinite(value) or value <= 0.0:
        raise GlbExportError("INVALID_PARAMETER", "unit_scale must be a finite positive number (e.g. 0.001 mm->m, 1.0 mm)")
    if value < MIN_UNIT_SCALE or value > MAX_UNIT_SCALE:
        raise GlbExportError(
            "INVALID_PARAMETER",
            f"unit_scale must be within [{MIN_UNIT_SCALE:g}, {MAX_UNIT_SCALE:g}]",
        )
    return value


def _validate_up_axis(up_axis: Any) -> str:
    if not isinstance(up_axis, str):
        raise GlbExportError("INVALID_PARAMETER", "up_axis must be 'Z' or 'Y'")
    value = up_axis.strip().upper()
    if value not in _UP_AXIS_CHOICES:
        raise GlbExportError("INVALID_PARAMETER", f"up_axis must be 'Z' or 'Y', got {up_axis!r}")
    return value


def _validate_tolerances(linear_tolerance_mm: Any, angular_tolerance_rad: Any) -> tuple[float, float]:
    for label, value, lo, hi in (
        ("linear_tolerance_mm", linear_tolerance_mm, MIN_LINEAR_TOLERANCE_MM, MAX_LINEAR_TOLERANCE_MM),
        ("angular_tolerance_rad", angular_tolerance_rad, MIN_ANGULAR_TOLERANCE_RAD, MAX_ANGULAR_TOLERANCE_RAD),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise GlbExportError("INVALID_PARAMETER", f"{label} must be a finite number")
        if not (lo <= float(value) <= hi):
            raise GlbExportError("INVALID_PARAMETER", f"{label} must be within [{lo:g}, {hi:g}], got {value!r}")
    return float(linear_tolerance_mm), float(angular_tolerance_rad)


def _validate_name(name: Any, fallback: str = "mesh") -> str:
    if name is None:
        return fallback
    if not isinstance(name, str):
        raise GlbExportError("INVALID_PARAMETER", "name must be a string")
    # 只保留最后一段文件名（不把目录带进节点名 / 元数据），去掉控制字符
    text = Path(name.strip()).name
    text = "".join(ch for ch in text if ch >= " " and ch != "\x7f").strip()
    if not text:
        return fallback
    return text[:120]


def _basename(path: str | Path) -> str:
    """仅返回文件名（不含目录），用于错误消息与元数据——永不泄露本机目录路径。"""
    return Path(str(path)).name[:200]


def _check_source_file(path: str | Path) -> Path:
    p = Path(path)
    name = _basename(p)
    try:
        exists = p.exists()
    except OSError:
        exists = False
    if not exists or not p.is_file():
        raise GlbExportError("FILE_NOT_FOUND", f"source file not found: {name!r}")
    try:
        size = p.stat().st_size
    except OSError:
        raise GlbExportError("FILE_NOT_FOUND", f"source file not readable: {name!r}") from None
    if size <= 0:
        raise GlbExportError("EMPTY_FILE", f"source file is empty (0 bytes): {name!r}")
    if size > MAX_SOURCE_BYTES:
        raise GlbExportError(
            "FILE_TOO_LARGE",
            f"source file exceeds {MAX_SOURCE_BYTES} bytes limit: {name!r}",
            bytes=size,
            limit=MAX_SOURCE_BYTES,
        )
    return p


def _file_meta(p: Path, fmt: str) -> dict[str, Any]:
    with p.open("rb") as fh:
        sha = hashlib.file_digest(fh, "sha256").hexdigest()
    return {"format": fmt, "basename": _basename(p), "bytes": int(p.stat().st_size), "sha256": sha}


# --------------------------------------------------------------------------- #
# 几何读入（真实 STEP 三角化 / STL 网格）
# --------------------------------------------------------------------------- #
def _load_stl_arrays(path: Path) -> tuple[np.ndarray, np.ndarray]:
    import trimesh  # 仓库既有依赖（pyproject: trimesh>=5.2,<6）

    name = _basename(path)
    try:
        mesh = trimesh.load(str(path), force="mesh")
    except Exception as exc:  # noqa: BLE001 - 损坏输入统一转结构化错误
        raise GlbExportError("GEOMETRY_LOAD_FAILED", f"failed to load STL file {name!r}: {type(exc).__name__}") from None
    if not isinstance(mesh, trimesh.Trimesh) or len(mesh.faces) == 0:
        raise GlbExportError("EMPTY_MESH", f"STL file contains no triangles: {name!r}")
    vertices = np.asarray(mesh.vertices, dtype=np.float64)
    faces = np.asarray(mesh.faces, dtype=np.int64)
    return vertices, faces


def _load_step_arrays(path: Path, linear_tolerance_mm: float, angular_tolerance_rad: float) -> tuple[np.ndarray, np.ndarray]:
    from build123d import import_step  # 仓库既有依赖（build123d 0.15.*）

    name = _basename(path)
    try:
        shape = import_step(str(path))
    except Exception as exc:  # noqa: BLE001
        raise GlbExportError("GEOMETRY_LOAD_FAILED", f"failed to load STEP file {name!r}: {type(exc).__name__}") from None
    # 损坏 STEP 时 OCCT 可能不抛异常而是返回空 Compound —— 必须识别，绝不当作合法几何。
    try:
        face_count = len(shape.faces()) if shape is not None else 0
    except Exception:  # noqa: BLE001
        face_count = 0
    if face_count == 0:
        raise GlbExportError(
            "GEOMETRY_LOAD_FAILED",
            f"failed to load STEP file {name!r}: no B-rep faces (corrupt or non-solid STEP)",
        )
    try:
        bd_vertices, bd_triangles = shape.tessellate(linear_tolerance_mm, angular_tolerance_rad)
    except Exception as exc:  # noqa: BLE001
        raise GlbExportError("GEOMETRY_LOAD_FAILED", f"STEP tessellation failed for {name!r}: {type(exc).__name__}") from exc
    if not bd_triangles:
        raise GlbExportError("EMPTY_MESH", f"STEP tessellation produced no triangles: {name!r}")
    vertices = np.asarray([[float(v.X), float(v.Y), float(v.Z)] for v in bd_vertices], dtype=np.float64)
    faces = np.asarray(bd_triangles, dtype=np.int64)
    return vertices, faces


# --------------------------------------------------------------------------- #
# 网格清理 + 变换
# --------------------------------------------------------------------------- #
def _clean_mesh(vertices: np.ndarray, faces: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, int]:
    """校验索引/数值并丢弃退化三角形；返回 (vertices_mm, faces, unit_normals, dropped)。"""
    v = np.asarray(vertices, dtype=np.float64)
    f = np.asarray(faces)
    if v.ndim != 2 or v.shape[1] != 3 or v.shape[0] == 0:
        raise GlbExportError("INVALID_MESH", "vertices must be a non-empty (N, 3) array")
    if not np.isfinite(v).all():
        raise GlbExportError("INVALID_MESH", "vertices contain NaN/inf coordinates")
    if f.size == 0:
        raise GlbExportError("EMPTY_MESH", "mesh has no triangles")
    if f.ndim != 2 or f.shape[1] != 3:
        raise GlbExportError("INVALID_MESH", "faces must be an (M, 3) integer array")
    if not np.issubdtype(f.dtype, np.integer):
        if np.issubdtype(f.dtype, np.floating) and np.isfinite(f).all() and np.all(f == np.round(f)):
            f = f.astype(np.int64)
        else:
            raise GlbExportError("INVALID_MESH", "faces must be integer vertex indices")
    f = f.astype(np.int64, copy=False)
    if int(f.min()) < 0 or int(f.max()) >= v.shape[0]:
        raise GlbExportError(
            "INVALID_MESH",
            "face vertex index out of range",
            vertices=int(v.shape[0]),
            index_min=int(f.min()),
            index_max=int(f.max()),
        )
    distinct = (f[:, 0] != f[:, 1]) & (f[:, 1] != f[:, 2]) & (f[:, 0] != f[:, 2])
    a = v[f[:, 0]]
    b = v[f[:, 1]]
    c = v[f[:, 2]]
    cross = np.cross(b - a, c - a)
    norm = np.linalg.norm(cross, axis=1)
    ok = distinct & np.isfinite(norm) & (norm > 0.0)
    dropped = int((~ok).sum())
    if not ok.any():
        raise GlbExportError("EMPTY_MESH", "mesh has only degenerate (zero-area) triangles", dropped=dropped)
    f = f[ok]
    cross = cross[ok]
    norm = norm[ok]
    if int(f.shape[0]) > MAX_TRIANGLES or int(f.shape[0]) * 3 > MAX_VERTICES:
        raise GlbExportError(
            "MESH_TOO_LARGE",
            f"mesh has too many triangles ({int(f.shape[0])} > {MAX_TRIANGLES})",
            triangles=int(f.shape[0]),
            limit=MAX_TRIANGLES,
        )
    unit_normals = cross / norm[:, None]
    return v, f, unit_normals, dropped


def _transform(
    vertices_mm: np.ndarray,
    unit_normals: np.ndarray,
    unit_scale: float,
    up_axis: str,
) -> tuple[np.ndarray, np.ndarray]:
    """应用轴向旋转（可选）与单位缩放。返回 (gltf 位置 float64, gltf 法线 float64)。"""
    pos = vertices_mm * unit_scale
    nrm = unit_normals
    if up_axis == "Y":
        # 绕 X 轴 -90° 的纯旋转: (x, y, z) -> (x, z, -y)，det = +1，Z-up -> Y-up
        pos = np.stack([pos[:, 0], pos[:, 2], -pos[:, 1]], axis=1)
        nrm = np.stack([nrm[:, 0], nrm[:, 2], -nrm[:, 1]], axis=1)
    return pos, nrm


def _bbox(vertices: np.ndarray) -> dict[str, list[float]]:
    lo = vertices.min(axis=0)
    hi = vertices.max(axis=0)
    return {
        "min": [float(x) for x in lo],
        "max": [float(x) for x in hi],
        "size": [float(h - l) for l, h in zip(lo, hi)],
    }


# --------------------------------------------------------------------------- #
# 导出结果对象
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class GlbExportResult:
    """一次 GLB 导出：``glb`` 为规范 .glb 字节，``metadata`` 为可 JSON 序列化的摘要。"""

    glb: bytes
    metadata: dict[str, Any]

    @property
    def byte_length(self) -> int:
        return len(self.glb)

    def to_metadata(self) -> dict[str, Any]:
        return dict(self.metadata)


# --------------------------------------------------------------------------- #
# 核心：组装 GLB 字节
# --------------------------------------------------------------------------- #
def _assemble_from_arrays(
    vertices_mm: np.ndarray,
    faces: np.ndarray,
    *,
    source_meta: dict[str, Any],
    material: PbrMaterialPreset,
    unit_scale: float,
    up_axis: str,
    name: str,
    tessellation: dict[str, float] | None,
) -> GlbExportResult:
    v_mm, f, unit_normals, dropped = _clean_mesh(vertices_mm, faces)
    source_triangles = int(f.shape[0]) + dropped
    pos_f64, nrm_f64 = _transform(v_mm, unit_normals, unit_scale, up_axis)

    # float32 落盘（glTF 标准精度）；位置/法线按 float32 位型去重建索引（平面法线保留硬边）
    pos32 = pos_f64.astype("<f4")
    nrm32 = nrm_f64.astype("<f4")
    tri_pos = pos32[f]  # (M, 3, 3)
    tri_nrm = np.broadcast_to(nrm32[:, None, :], (f.shape[0], 3, 3))
    flat = np.concatenate([tri_pos.reshape(-1, 3), tri_nrm.reshape(-1, 3)], axis=1).astype("<f4")
    unique_rows, inverse = np.unique(flat, axis=0, return_inverse=True)
    vertex_count = int(unique_rows.shape[0])
    if vertex_count > MAX_VERTICES:
        raise GlbExportError("MESH_TOO_LARGE", f"GLB vertex count {vertex_count} exceeds limit {MAX_VERTICES}")
    out_pos = np.ascontiguousarray(unique_rows[:, :3], dtype="<f4")
    out_nrm = np.ascontiguousarray(unique_rows[:, 3:], dtype="<f4")
    triangular = f.shape[0]
    if vertex_count <= INDEX_COMPONENT_MAX_USHORT:
        index_dtype = np.dtype("<u2")
        index_component = COMPONENT_UNSIGNED_SHORT
    else:
        index_dtype = np.dtype("<u4")
        index_component = COMPONENT_UNSIGNED_INT
    indices = np.ascontiguousarray(inverse.reshape(-1).astype(index_dtype))

    pos_bytes = out_pos.tobytes(order="C")
    nrm_bytes = out_nrm.tobytes(order="C")
    idx_bytes = indices.tobytes(order="C")
    bin_unpadded = pos_bytes + nrm_bytes + idx_bytes
    idx_byte_offset = len(pos_bytes) + len(nrm_bytes)

    # POSITION min/max 必须是实际 float32 数据的精确极值
    pos_min = [float(x) for x in out_pos.min(axis=0)]
    pos_max = [float(x) for x in out_pos.max(axis=0)]
    bbox_gltf = {"min": pos_min, "max": pos_max, "size": [float(hi - lo) for lo, hi in zip(pos_min, pos_max)]}
    bbox_source_mm = _bbox(v_mm)

    units = {
        "source": "mm",
        "encoding": _unit_label(unit_scale),
        "unit_scale": float(unit_scale),
        "note": "CAD 源几何单位为 mm；glTF 2.0 规范约定长度单位为米，默认 unit_scale=0.001（mm→m），unit_scale=1.0 保留 mm",
    }
    axes = {
        "source": "right-handed Z-up (CAD frame)",
        "encoding": "right-handed Y-up: (x, y, z) -> (x, z, -y)" if up_axis == "Y" else "right-handed Z-up (CAD frame, unchanged)",
        "up_axis": up_axis,
        "note": "默认保持 CAD Z-up 坐标系不变并如实记录；up_axis='Y' 时施加 det=+1 的纯旋转以匹配 glTF 惯例 +Y up",
    }
    geometry = {
        "vertices": vertex_count,
        "triangles": int(triangular),
        "source_triangles": source_triangles,
        "degenerate_triangles_dropped": dropped,
        "index_component_type": index_component,
        "index_count": int(indices.size),
        "shading": "flat per-facet normals; vertices deduplicated by (float32 position, float32 normal)",
    }
    extras: dict[str, Any] = {
        "schema": EXTRAS_SCHEMA,
        "format": "glTF 2.0 binary (.glb)",
        "source": source_meta,
        "units": units,
        "axes": axes,
        "geometry": geometry,
        "bbox_source_mm": bbox_source_mm,
        "bbox_gltf": bbox_gltf,
        "material": material.to_metadata(),
        "honesty": "几何全部来自真实 STEP 三角化 / STL 网格（零假几何、零补面）；包围盒与计数为本次导出实测。",
        "generator": GENERATOR,
    }
    if tessellation is not None:
        extras["tessellation"] = dict(tessellation)

    doc: dict[str, Any] = {
        "asset": {"version": "2.0", "generator": GENERATOR, "extras": extras},
        "scene": 0,
        "scenes": [{"name": "scene", "nodes": [0]}],
        "nodes": [{"name": name, "mesh": 0}],
        "meshes": [
            {
                "name": name,
                "primitives": [
                    {
                        "attributes": {"POSITION": 0, "NORMAL": 1},
                        "indices": 2,
                        "material": 0,
                        "mode": MODE_TRIANGLES,
                    }
                ],
            }
        ],
        "materials": [material.to_gltf_material()],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": COMPONENT_FLOAT,
                "count": vertex_count,
                "type": "VEC3",
                "min": pos_min,
                "max": pos_max,
            },
            {
                "bufferView": 1,
                "componentType": COMPONENT_FLOAT,
                "count": vertex_count,
                "type": "VEC3",
            },
            {
                "bufferView": 2,
                "componentType": index_component,
                "count": int(indices.size),
                "type": "SCALAR",
            },
        ],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bytes), "byteStride": 12, "target": TARGET_ARRAY_BUFFER},
            {
                "buffer": 0,
                "byteOffset": len(pos_bytes),
                "byteLength": len(nrm_bytes),
                "byteStride": 12,
                "target": TARGET_ARRAY_BUFFER,
            },
            {
                "buffer": 0,
                "byteOffset": idx_byte_offset,
                "byteLength": len(idx_bytes),
                "target": TARGET_ELEMENT_ARRAY_BUFFER,
            },
        ],
        "buffers": [{"byteLength": len(bin_unpadded)}],
    }

    json_raw = json.dumps(doc, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    json_pad = (-len(json_raw)) % 4
    json_chunk = json_raw + b" " * json_pad
    bin_pad = (-len(bin_unpadded)) % 4
    bin_chunk = bin_unpadded + b"\x00" * bin_pad

    total = GLB_HEADER_BYTES + CHUNK_HEADER_BYTES + len(json_chunk) + CHUNK_HEADER_BYTES + len(bin_chunk)
    glb = b"".join(
        [
            struct.pack("<III", GLB_MAGIC, GLB_VERSION, total),
            struct.pack("<II", len(json_chunk), CHUNK_TYPE_JSON),
            json_chunk,
            struct.pack("<II", len(bin_chunk), CHUNK_TYPE_BIN),
            bin_chunk,
        ]
    )
    if len(glb) != total:  # pragma: no cover - 防御性断言
        raise GlbExportError("INTERNAL_ERROR", "GLB length mismatch while assembling bytes")

    metadata: dict[str, Any] = {
        "ok": True,
        "module": "glb_export",
        "format": "glTF 2.0 binary (.glb)",
        "glb": {
            "magic": "glTF",
            "magic_hex": "0x46546C67",
            "version": GLB_VERSION,
            "bytes": len(glb),
            "json_chunk_bytes": CHUNK_HEADER_BYTES + len(json_chunk),
            "bin_chunk_bytes": CHUNK_HEADER_BYTES + len(bin_chunk),
            "json_raw_bytes": len(json_raw),
            "json_padding_bytes": json_pad,
            "bin_raw_bytes": len(bin_unpadded),
            "bin_padding_bytes": bin_pad,
            "sha256": hashlib.sha256(glb).hexdigest(),
        },
        "mesh": {
            "vertices": vertex_count,
            "triangles": int(triangular),
            "source_triangles": source_triangles,
            "degenerate_triangles_dropped": dropped,
            "index_component_type": index_component,
            "index_count": int(indices.size),
            "shading": geometry["shading"],
            "name": name,
        },
        "bbox_source_mm": bbox_source_mm,
        "bbox_gltf": bbox_gltf,
        "units": units,
        "axes": axes,
        "material": material.to_metadata(),
        "source": source_meta,
        "tessellation": dict(tessellation) if tessellation is not None else None,
    }
    return GlbExportResult(glb=glb, metadata=metadata)


# --------------------------------------------------------------------------- #
# 对外导出入口
# --------------------------------------------------------------------------- #
def export_glb_from_mesh(
    vertices_mm: Sequence[Sequence[float]] | np.ndarray,
    faces: Sequence[Sequence[int]] | np.ndarray,
    *,
    material: str | None = DEFAULT_MATERIAL,
    unit_scale: float = DEFAULT_UNIT_SCALE,
    up_axis: str = "Z",
    name: str | None = None,
    source_format: str = "mesh",
    source_name: str | None = None,
) -> GlbExportResult:
    """从内存网格（顶点 mm + 三角形索引）导出 GLB。"""
    scale = _validate_unit_scale(unit_scale)
    axis = _validate_up_axis(up_axis)
    preset = resolve_material(material)
    node_name = _validate_name(name or source_name, fallback="mesh")
    source_meta: dict[str, Any] = {
        "format": str(source_format),
        "basename": _basename(source_name) if source_name else None,
        "bytes": None,
        "sha256": None,
    }
    return _assemble_from_arrays(
        np.asarray(vertices_mm, dtype=np.float64),
        np.asarray(faces),
        source_meta=source_meta,
        material=preset,
        unit_scale=scale,
        up_axis=axis,
        name=node_name,
        tessellation=None,
    )


def export_glb_from_stl(
    stl_path: str | Path,
    *,
    material: str | None = DEFAULT_MATERIAL,
    unit_scale: float = DEFAULT_UNIT_SCALE,
    up_axis: str = "Z",
    name: str | None = None,
) -> GlbExportResult:
    """从真实 STL 网格文件导出 GLB（STL 无单位，按 CAD 惯例视为 mm）。"""
    scale = _validate_unit_scale(unit_scale)
    axis = _validate_up_axis(up_axis)
    preset = resolve_material(material)
    p = _check_source_file(stl_path)
    node_name = _validate_name(name, fallback=p.stem)
    vertices, faces = _load_stl_arrays(p)
    return _assemble_from_arrays(
        vertices,
        faces,
        source_meta=_file_meta(p, "stl"),
        material=preset,
        unit_scale=scale,
        up_axis=axis,
        name=node_name,
        tessellation=None,
    )


def export_glb_from_step(
    step_path: str | Path,
    *,
    material: str | None = DEFAULT_MATERIAL,
    unit_scale: float = DEFAULT_UNIT_SCALE,
    up_axis: str = "Z",
    name: str | None = None,
    linear_tolerance_mm: float = DEFAULT_LINEAR_TOLERANCE_MM,
    angular_tolerance_rad: float = DEFAULT_ANGULAR_TOLERANCE_RAD,
) -> GlbExportResult:
    """从真实 STEP 文件导出 GLB（build123d/OCCT 读入 + 三角化；源单位 mm）。"""
    scale = _validate_unit_scale(unit_scale)
    axis = _validate_up_axis(up_axis)
    preset = resolve_material(material)
    lin, ang = _validate_tolerances(linear_tolerance_mm, angular_tolerance_rad)
    p = _check_source_file(step_path)
    node_name = _validate_name(name, fallback=p.stem)
    vertices, faces = _load_step_arrays(p, lin, ang)
    tessellation = {
        "linear_tolerance_mm": lin,
        "angular_tolerance_rad": ang,
        "method": "build123d.import_step + Shape.tessellate (OCCT B-rep triangulation)",
    }
    return _assemble_from_arrays(
        vertices,
        faces,
        source_meta=_file_meta(p, "step"),
        material=preset,
        unit_scale=scale,
        up_axis=axis,
        name=node_name,
        tessellation=tessellation,
    )


def export_glb(
    source_path: str | Path,
    *,
    material: str | None = DEFAULT_MATERIAL,
    unit_scale: float = DEFAULT_UNIT_SCALE,
    up_axis: str = "Z",
    name: str | None = None,
    linear_tolerance_mm: float = DEFAULT_LINEAR_TOLERANCE_MM,
    angular_tolerance_rad: float = DEFAULT_ANGULAR_TOLERANCE_RAD,
) -> GlbExportResult:
    """按后缀分派导出：``.step/.stp`` → STEP 三角化；``.stl`` → STL 网格。"""
    suffix = Path(str(source_path)).suffix.lower()
    if suffix in (".step", ".stp"):
        return export_glb_from_step(
            source_path,
            material=material,
            unit_scale=unit_scale,
            up_axis=up_axis,
            name=name,
            linear_tolerance_mm=linear_tolerance_mm,
            angular_tolerance_rad=angular_tolerance_rad,
        )
    if suffix == ".stl":
        return export_glb_from_stl(source_path, material=material, unit_scale=unit_scale, up_axis=up_axis, name=name)
    raise GlbExportError(
        "UNSUPPORTED_FORMAT",
        f"unsupported source format {suffix or '(none)'!r}; supported: .step, .stp, .stl",
    )


def write_glb_file(out_path: str | Path, source_path: str | Path, **kwargs: Any) -> GlbExportResult:
    """导出并落盘到 ``out_path``（返回原始导出结果）。"""
    result = export_glb(source_path, **kwargs)
    out = Path(out_path)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(result.glb)
    except OSError as exc:
        raise GlbExportError("WRITE_FAILED", f"failed to write GLB file {_basename(out)!r}: {type(exc).__name__}") from None
    return result


__all__ = [
    "CHUNK_TYPE_BIN",
    "CHUNK_TYPE_JSON",
    "COMPONENT_FLOAT",
    "COMPONENT_UNSIGNED_INT",
    "COMPONENT_UNSIGNED_SHORT",
    "DEFAULT_ANGULAR_TOLERANCE_RAD",
    "DEFAULT_LINEAR_TOLERANCE_MM",
    "DEFAULT_MATERIAL",
    "DEFAULT_UNIT_SCALE",
    "EXTRAS_SCHEMA",
    "GLB_HEADER_BYTES",
    "GLB_MAGIC",
    "GLB_MEDIA_TYPE",
    "GLB_VERSION",
    "GENERATOR",
    "MATERIAL_ALIASES",
    "MATERIAL_PRESETS",
    "MAX_SOURCE_BYTES",
    "MAX_TRIANGLES",
    "PbrMaterialPreset",
    "GlbExportError",
    "GlbExportResult",
    "export_glb",
    "export_glb_from_mesh",
    "export_glb_from_step",
    "export_glb_from_stl",
    "linear_to_srgb",
    "resolve_material",
    "srgb_to_linear",
    "write_glb_file",
]
