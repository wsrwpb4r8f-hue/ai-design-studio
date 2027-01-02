"""C2 文件格式补齐：真实几何读入共享层（OBJ / 3MF / IGES / DXF）。

只做「真实输入 → 真实数组」的读入与清理，不产出任何假几何：

  * ``.step/.stp`` → ``build123d.import_step`` + ``Shape.tessellate(linear, angular)``
    （OCCT B-rep 三角化，与 ``ais.export.glb`` 完全同源同参）；
  * ``.stl`` → ``trimesh`` 读三角网格（与 ``ais.export.glb`` 同源）；
  * 清理校验复用 ``ais.export.glb._clean_mesh``：拒绝 NaN/inf、越界索引、空面表、
    全退化面，零面积三角形被丢弃并如实计数（绝不补面、绝不输出假立方体）。

错误类型 ``ExportFormatError`` 继承 ``ais.export.glb.GlbExportError``，沿用同一套
稳定错误码口径（``FILE_NOT_FOUND`` / ``EMPTY_FILE`` / ``FILE_TOO_LARGE`` /
``UNSUPPORTED_FORMAT`` / ``GEOMETRY_LOAD_FAILED`` / ``EMPTY_MESH`` /
``INVALID_MESH`` / ``MESH_TOO_LARGE`` / ``INVALID_PARAMETER``），消息只含文件名、
绝不回显本机目录路径。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from ais import __version__
from ais.export.glb import (
    DEFAULT_ANGULAR_TOLERANCE_RAD,
    DEFAULT_LINEAR_TOLERANCE_MM,
    MAX_SOURCE_BYTES,
    MAX_TRIANGLES,
    GlbExportError,
    _basename,
    _bbox,
    _check_source_file,
    _clean_mesh,
    _file_meta,
    _load_step_arrays,
    _load_stl_arrays,
    _validate_name,
    _validate_tolerances,
)

GENERATOR = f"AI Design Studio {__version__}"
GENERATOR_TAG = "ais.export.formats.c2"
STEP_SUFFIXES = frozenset({".step", ".stp"})
STL_SUFFIXES = frozenset({".stl"})
MESH_SOURCE_SUFFIXES = STEP_SUFFIXES | STL_SUFFIXES

#: 生成文件大小的防御性上限（本地服务防一次性 OOM；超过即结构化报错）。
MAX_OUTPUT_BYTES = 256 * 1024 * 1024


class ExportFormatError(GlbExportError):
    """C2 导出结构化失败（继承 ``GlbExportError`` 的 ``code/message/details`` 口径）。"""


def _wrap_glb_error(exc: GlbExportError) -> ExportFormatError:
    return ExportFormatError(exc.code, exc.message, **exc.details)


def check_source_file(path: str | Path) -> Path:
    """校验源文件存在/非空/不超限（错误转成 ``ExportFormatError``，不泄露目录）。"""
    try:
        return _check_source_file(path)
    except GlbExportError as exc:
        raise _wrap_glb_error(exc) from None


def validate_name(name: str | None, fallback: str = "mesh") -> str:
    try:
        return _validate_name(name, fallback=fallback)
    except GlbExportError as exc:
        raise _wrap_glb_error(exc) from None


def validate_tolerances(linear_tolerance_mm: Any, angular_tolerance_rad: Any) -> tuple[float, float]:
    try:
        return _validate_tolerances(linear_tolerance_mm, angular_tolerance_rad)
    except GlbExportError as exc:
        raise _wrap_glb_error(exc) from None


def file_meta(path: Path, fmt: str) -> dict[str, Any]:
    return _file_meta(path, fmt)


def bbox_summary(vertices_mm: np.ndarray) -> dict[str, list[float]]:
    return _bbox(vertices_mm)


def weld_vertices_exact(vertices_mm: np.ndarray, faces: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """按 float64 坐标精确相等焊合重复顶点（OCCT 三角化在共享边上给每个面各发一份顶点副本）。

    返回 ``(unique_vertices sorted lexicographically, remapped_faces)``；不改变几何位置，
    只把坐标完全相同的顶点合并为同一索引，使输出网格按索引即生成闭合流形（每条无向边恰被
    两个方向相反的三角面共享）。焊合只依坐标精确相等，不做容差模糊合并。
    """
    v = np.ascontiguousarray(vertices_mm, dtype=np.float64)
    f = np.ascontiguousarray(faces, dtype=np.int64)
    uniq, inverse = np.unique(v, axis=0, return_inverse=True)
    remapped = inverse.reshape(-1)[f]
    return uniq.astype(np.float64), remapped.astype(np.int64)


@dataclass
class MeshData:
    """清理后的真实三角网格（单位 mm，CAD 右手 Z-up）。"""

    vertices_mm: np.ndarray  # (N, 3) float64
    faces: np.ndarray  # (M, 3) int64
    unit_normals: np.ndarray  # (M, 3) float64，按右手定则 (b-a)x(c-a) 的单位法线
    degenerate_dropped: int
    source_meta: dict[str, Any]
    tessellation: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def vertex_count(self) -> int:
        return int(self.vertices_mm.shape[0])

    @property
    def face_count(self) -> int:
        return int(self.faces.shape[0])

    @property
    def bbox(self) -> dict[str, list[float]]:
        return bbox_summary(self.vertices_mm)


def load_mesh_arrays(
    path: str | Path,
    *,
    linear_tolerance_mm: float | None = None,
    angular_tolerance_rad: float | None = None,
    expected_suffixes: frozenset[str] = MESH_SOURCE_SUFFIXES,
) -> MeshData:
    """从真实 STEP（三角化）或 STL（网格）读入并清理为 ``MeshData``。

    * STEP：``linear_tolerance_mm`` / ``angular_tolerance_rad`` 缺省用 GLB 同款默认
      （0.05 mm / 0.15 rad）；给值则先做范围校验（``INVALID_PARAMETER``）；
    * STL：STL 无容差参数，显式传入任一容差 → ``INVALID_PARAMETER``；
    * 后缀不在 ``expected_suffixes`` → ``UNSUPPORTED_FORMAT``。
    """
    p = check_source_file(path)
    name = _basename(p)
    suffix = p.suffix.lower()
    if suffix not in expected_suffixes:
        shown = suffix or "(none)"
        allowed = ", ".join(sorted(expected_suffixes))
        raise ExportFormatError(
            "UNSUPPORTED_FORMAT",
            f"unsupported source format {shown!r} for file {name!r}; supported: {allowed}",
        )

    if suffix in STEP_SUFFIXES:
        lin = DEFAULT_LINEAR_TOLERANCE_MM if linear_tolerance_mm is None else linear_tolerance_mm
        ang = DEFAULT_ANGULAR_TOLERANCE_RAD if angular_tolerance_rad is None else angular_tolerance_rad
        lin, ang = validate_tolerances(lin, ang)
        try:
            vertices, faces = _load_step_arrays(p, lin, ang)
        except GlbExportError as exc:
            raise _wrap_glb_error(exc) from None
        source_meta = file_meta(p, "step")
        tessellation: dict[str, Any] | None = {
            "linear_tolerance_mm": lin,
            "angular_tolerance_rad": ang,
            "method": "build123d.import_step + Shape.tessellate (OCCT B-rep triangulation)",
        }
    else:
        if linear_tolerance_mm is not None or angular_tolerance_rad is not None:
            raise ExportFormatError(
                "INVALID_PARAMETER",
                "linear_tolerance_mm / angular_tolerance_rad apply to STEP input only (STL is already a mesh)",
            )
        try:
            vertices, faces = _load_stl_arrays(p)
        except GlbExportError as exc:
            raise _wrap_glb_error(exc) from None
        source_meta = file_meta(p, "stl")
        tessellation = None

    try:
        v_mm, f, unit_normals, dropped = _clean_mesh(vertices, faces)
    except GlbExportError as exc:
        raise _wrap_glb_error(exc) from None
    if int(f.shape[0]) > MAX_TRIANGLES:
        raise ExportFormatError(
            "MESH_TOO_LARGE",
            f"mesh has too many triangles ({int(f.shape[0])} > {MAX_TRIANGLES})",
            triangles=int(f.shape[0]),
            limit=MAX_TRIANGLES,
        )
    return MeshData(
        vertices_mm=np.asarray(v_mm, dtype=np.float64),
        faces=np.asarray(f, dtype=np.int64),
        unit_normals=np.asarray(unit_normals, dtype=np.float64),
        degenerate_dropped=int(dropped),
        source_meta=source_meta,
        tessellation=tessellation,
    )


def load_mesh_from_memory(
    vertices_mm: Any,
    faces: Any,
    *,
    source_format: str = "mesh",
    source_name: str | None = None,
) -> MeshData:
    """从内存网格（顶点 mm + 三角形索引）构造 ``MeshData``（同样走严格清理）。"""
    try:
        v_mm, f, unit_normals, dropped = _clean_mesh(
            np.asarray(vertices_mm, dtype=np.float64), np.asarray(faces)
        )
    except GlbExportError as exc:
        raise _wrap_glb_error(exc) from None
    if int(f.shape[0]) > MAX_TRIANGLES:
        raise ExportFormatError(
            "MESH_TOO_LARGE",
            f"mesh has too many triangles ({int(f.shape[0])} > {MAX_TRIANGLES})",
            triangles=int(f.shape[0]),
            limit=MAX_TRIANGLES,
        )
    source_meta: dict[str, Any] = {
        "format": str(source_format),
        "basename": _basename(source_name) if source_name else None,
        "bytes": None,
        "sha256": None,
    }
    return MeshData(
        vertices_mm=np.asarray(v_mm, dtype=np.float64),
        faces=np.asarray(f, dtype=np.int64),
        unit_normals=np.asarray(unit_normals, dtype=np.float64),
        degenerate_dropped=int(dropped),
        source_meta=source_meta,
        tessellation=None,
    )


__all__ = [
    "ExportFormatError",
    "GENERATOR",
    "GENERATOR_TAG",
    "MAX_OUTPUT_BYTES",
    "MAX_SOURCE_BYTES",
    "MESH_SOURCE_SUFFIXES",
    "MeshData",
    "STEP_SUFFIXES",
    "STL_SUFFIXES",
    "bbox_summary",
    "check_source_file",
    "file_meta",
    "load_mesh_arrays",
    "load_mesh_from_memory",
    "validate_name",
    "validate_tolerances",
    "weld_vertices_exact",
]
