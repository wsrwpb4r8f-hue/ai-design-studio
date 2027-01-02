"""OBJ（Wavefront ``.obj``）3D 导出：真实 STEP 三角化 / STL 网格 → 规范文本 OBJ。

设计边界（诚实、零假几何）：
  * **几何只来自真实输入**：``.step/.stp`` 走 ``build123d.import_step`` +
    ``Shape.tessellate``（默认 0.05 mm / 0.15 rad，与 GLB 导出同源同参）；``.stl``
    走 ``trimesh``；损坏输入 / 空网格 / 越界索引 / NaN 一律结构化 ``ExportFormatError``
    （绝不输出假立方体）；
  * **写入器为纯 stdlib**（文本拼装 + ``hashlib``），零新依赖；
  * **格式**：每行 ``v x y z``（9 位有效数字，单位 mm、CAD 右手 Z-up）、``vn nx ny nz``
    （逐面平板法线，按右手定则 ``(v1-v0)×(v2-v0)`` 单位化，按 float32 位型去重）、
    ``f a//na b//nb c//nc``（1 起始索引，顶点/法线索引同一面共享该面法线 → 硬边平面着色）、
    ``s off`` 关闭平滑组；头部注释写明生成器、单位、轴向、顶点/面数；
  * **材质**：默认**单文件** ``.obj``（不引用外部 ``.mtllib``，头部注释记录 PBR 预设 id）；
    ``include_mtl=True`` 时额外生成轻量 ``.mtl`` 侧车（``newmtl`` / ``Kd`` 取预设 sRGB /
    ``Ns`` 由粗糙度近似 / ``d 1.0``），OBJ 内写 ``mtllib <name>.mtl`` + ``usemtl <id>``；
    MTL 只作显示用近似映射，不是光学实测；
  * **独立回读**：测试用自写解析器解析 ``v``/``vn``/``f``，校验顶点/面片数一致、法线
    单位长度且与三角面几何一致、包围盒误差、闭合可定向（每条无向边恰被两个面以相反方向
    共享）与有向体积。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

import numpy as np

from ais.export.geometry_io import (
    GENERATOR,
    GENERATOR_TAG,
    MESH_SOURCE_SUFFIXES,
    STEP_SUFFIXES,
    ExportFormatError,
    MeshData,
    bbox_summary,
    load_mesh_arrays,
    load_mesh_from_memory,
    validate_name,
    weld_vertices_exact,
)
from ais.export.glb import (
    DEFAULT_ANGULAR_TOLERANCE_RAD,
    DEFAULT_LINEAR_TOLERANCE_MM,
    DEFAULT_MATERIAL,
    GlbExportError,
    PbrMaterialPreset,
    resolve_material,
)

OBJ_MEDIA_TYPE = "model/obj"
OBJ_EXTENSION = ".obj"
MTL_EXTENSION = ".mtl"
MTL_MEDIA_TYPE = "text/plain"
OBJ_UNITS = "mm"
OBJ_UP_AXIS = "Z"
NORMAL_DECIMALS = 9  # 9 位有效数字


def _fmt(value: float) -> str:
    v = float(value)
    if v == 0.0:
        v = 0.0  # 消除 -0
    return f"{v:.9g}"


@dataclass(frozen=True)
class ObjExportResult:
    """一次 OBJ 导出：``obj`` 为 UTF-8 文本字节，``mtl`` 为可选侧车字节。"""

    obj: bytes
    metadata: dict[str, Any]
    mtl: bytes | None = None

    @property
    def byte_length(self) -> int:
        return len(self.obj)

    def to_metadata(self) -> dict[str, Any]:
        return dict(self.metadata)


def _resolve_material(material: str | None) -> PbrMaterialPreset:
    try:
        return resolve_material(material)
    except GlbExportError as exc:
        raise ExportFormatError(exc.code, exc.message, **exc.details) from None


def _mtl_bytes(preset: PbrMaterialPreset) -> bytes:
    """轻量 Wavefront MTL：显示用近似映射（非光学实测）。"""
    r8, g8, b8 = preset.base_color_srgb_8bit
    kd = (r8 / 255.0, g8 / 255.0, b8 / 255.0)
    # Phong 高光指数：粗糙度越低 Ns 越高（0..1000 的常用工程近似，非实测）
    ns = max(0.0, min(1000.0, ((1.0 - float(preset.roughness)) ** 2) * 1000.0))
    ks = 0.04 + 0.5 * float(preset.metallic) * (1.0 - float(preset.roughness))
    lines = [
        f"# {GENERATOR} (ais.export.obj) - lightweight Wavefront MTL",
        f"# display-only approximation mapped from PBR preset '{preset.id}' (not measured)",
        f"newmtl {preset.id}",
        "Ka 0.2 0.2 0.2",
        f"Kd {kd[0]:.6f} {kd[1]:.6f} {kd[2]:.6f}",
        f"Ks {ks:.6f} {ks:.6f} {ks:.6f}",
        f"Ns {ns:.3f}",
        "d 1.0",
        "illum 2",
        "",
    ]
    return "\n".join(lines).encode("ascii")


def _assemble_obj(
    mesh: MeshData,
    *,
    name: str,
    preset: PbrMaterialPreset,
    include_mtl: bool,
    mtl_basename: str | None,
) -> ObjExportResult:
    source_vertices = mesh.vertex_count
    v, f = weld_vertices_exact(mesh.vertices_mm, mesh.faces)
    n = mesh.unit_normals
    if int(f.shape[0]) == 0 or int(v.shape[0]) == 0:  # pragma: no cover - 上游已拦
        raise ExportFormatError("EMPTY_MESH", "mesh has no triangles")

    # 逐面平板法线按 float32 位型去重（保持确定性）
    n32 = np.ascontiguousarray(n.astype("<f4"))
    unique_n, inverse_n = np.unique(n32, axis=0, return_inverse=True)
    normal_count = int(unique_n.shape[0])

    lines: list[str] = []
    lines.append(f"# {GENERATOR} ({GENERATOR_TAG}) - Wavefront OBJ")
    lines.append("# format: Wavefront OBJ (text)")
    lines.append(f"# units: {OBJ_UNITS} (1 OBJ unit = 1 mm)")
    lines.append(f"# up_axis: {OBJ_UP_AXIS} (right-handed CAD frame, unchanged)")
    lines.append(
        f"# vertices: {int(v.shape[0])}, faces: {int(f.shape[0])}, normals: {normal_count}"
    )
    lines.append(f"# source: {mesh.source_meta.get('format')} {mesh.source_meta.get('basename') or ''}".rstrip())
    lines.append(f"# material_preset: {preset.id} (flat per-face normals; smoothing off)")
    lines.append("# vertices welded by exact float64 coordinate equality (closed indexed mesh)")
    if include_mtl and mtl_basename:
        lines.append(f"mtllib {mtl_basename}")
    lines.append(f"o {name}")
    if include_mtl:
        lines.append(f"usemtl {preset.id}")
    lines.append("s off")

    for x, y, z in v:
        lines.append(f"v {_fmt(x)} {_fmt(y)} {_fmt(z)}")
    for nx, ny, nz in unique_n:
        lines.append(f"vn {_fmt(float(nx))} {_fmt(float(ny))} {_fmt(float(nz))}")

    inv = inverse_n.astype(np.int64) + 1
    fa = f[:, 0] + 1
    fb = f[:, 1] + 1
    fc = f[:, 2] + 1
    for k in range(int(f.shape[0])):
        ni = int(inv[k])
        lines.append(f"f {int(fa[k])}//{ni} {int(fb[k])}//{ni} {int(fc[k])}//{ni}")
    lines.append("")

    obj_bytes = ("\n".join(lines)).encode("utf-8")
    mtl_bytes = _mtl_bytes(preset) if include_mtl else None

    metadata: dict[str, Any] = {
        "ok": True,
        "module": "obj_export",
        "format": "Wavefront OBJ (.obj)",
        "obj": {
            "bytes": len(obj_bytes),
            "sha256": hashlib.sha256(obj_bytes).hexdigest(),
            "encoding": "utf-8",
            "line_count": len(lines),
            "media_type": OBJ_MEDIA_TYPE,
            "single_file": not include_mtl,
            "mtl_sidecar": bool(include_mtl),
            "mtl_basename": mtl_basename if include_mtl else None,
            "mtl_bytes": len(mtl_bytes) if mtl_bytes is not None else 0,
            "mtl_sha256": hashlib.sha256(mtl_bytes).hexdigest() if mtl_bytes is not None else None,
        },
        "mesh": {
            "vertices": int(v.shape[0]),
            "faces": int(f.shape[0]),
            "normals": normal_count,
            "source_vertices": source_vertices,
            "source_triangles": mesh.face_count + mesh.degenerate_dropped,
            "degenerate_triangles_dropped": mesh.degenerate_dropped,
            "vertex_welding": "exact float64 coordinate equality (OCCT per-face vertex copies merged)",
            "shading": "flat per-face normals (vn); vertices referenced with face normal index; s off",
            "name": name,
        },
        "bbox_source_mm": mesh.bbox,
        "units": {
            "unit": OBJ_UNITS,
            "note": "OBJ 本身无单位元数据；本导出按 CAD 惯例以 mm 写入并在此如实声明",
        },
        "axes": {
            "up_axis": OBJ_UP_AXIS,
            "frame": "right-handed CAD frame (unchanged)",
        },
        "material": {
            "preset": preset.id,
            "label": preset.label,
            "embedded": bool(include_mtl),
            "note": (
                "单文件 OBJ 仅在注释中记录预设 id；include_mtl=True 时生成轻量 .mtl 侧车"
                "（Kd 取预设 sRGB，Ns 为粗糙度近似），均为显示用近似而非光学实测"
            ),
            "reference": preset.reference,
        },
        "source": mesh.source_meta,
        "tessellation": mesh.tessellation,
        "honesty": (
            "几何全部来自真实 STEP 三角化 / STL 网格（零假几何、零补面）；v/vn/f 计数、"
            "包围盒与法线为本次导出实测。OBJ 无原生单位/闭合性字段，闭合性由回读解析器检验。"
        ),
        "generator": GENERATOR,
    }
    return ObjExportResult(obj=obj_bytes, metadata=metadata, mtl=mtl_bytes)


def _check_output_size(nbytes: int, kind: str) -> None:
    from ais.export.geometry_io import MAX_OUTPUT_BYTES

    if nbytes > MAX_OUTPUT_BYTES:  # pragma: no cover - 防御
        raise ExportFormatError(
            "MESH_TOO_LARGE",
            f"{kind} output exceeds {MAX_OUTPUT_BYTES} bytes limit",
            bytes=nbytes,
            limit=MAX_OUTPUT_BYTES,
        )


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #
def export_obj_from_mesh(
    vertices_mm: Sequence[Sequence[float]] | np.ndarray,
    faces: Sequence[Sequence[int]] | np.ndarray,
    *,
    name: str | None = None,
    material: str | None = DEFAULT_MATERIAL,
    source_format: str = "mesh",
    source_name: str | None = None,
    include_mtl: bool = False,
    mtl_basename: str | None = None,
) -> ObjExportResult:
    """从内存网格（顶点 mm + 三角形索引）导出 OBJ。"""
    preset = _resolve_material(material)
    node_name = validate_name(name or source_name, fallback="mesh")
    mesh = load_mesh_from_memory(vertices_mm, faces, source_format=source_format, source_name=source_name)
    if include_mtl and not mtl_basename:
        mtl_basename = f"{node_name}{MTL_EXTENSION}"
    res = _assemble_obj(mesh, name=node_name, preset=preset, include_mtl=include_mtl, mtl_basename=mtl_basename)
    _check_output_size(len(res.obj), "obj")
    return res


def export_obj_from_step(
    step_path: str | Path,
    *,
    name: str | None = None,
    material: str | None = DEFAULT_MATERIAL,
    linear_tolerance_mm: float = DEFAULT_LINEAR_TOLERANCE_MM,
    angular_tolerance_rad: float = DEFAULT_ANGULAR_TOLERANCE_RAD,
    include_mtl: bool = False,
    mtl_basename: str | None = None,
) -> ObjExportResult:
    """从真实 STEP 文件导出 OBJ（build123d/OCCT 读入 + 三角化；源单位 mm）。"""
    preset = _resolve_material(material)
    p = Path(step_path)
    node_name = validate_name(name, fallback=p.stem or "part")
    mesh = load_mesh_arrays(
        p,
        linear_tolerance_mm=linear_tolerance_mm,
        angular_tolerance_rad=angular_tolerance_rad,
        expected_suffixes=STEP_SUFFIXES,
    )
    if include_mtl and not mtl_basename:
        mtl_basename = f"{node_name}{MTL_EXTENSION}"
    res = _assemble_obj(mesh, name=node_name, preset=preset, include_mtl=include_mtl, mtl_basename=mtl_basename)
    _check_output_size(len(res.obj), "obj")
    return res


def export_obj_from_stl(
    stl_path: str | Path,
    *,
    name: str | None = None,
    material: str | None = DEFAULT_MATERIAL,
    include_mtl: bool = False,
    mtl_basename: str | None = None,
) -> ObjExportResult:
    """从真实 STL 网格文件导出 OBJ（STL 无单位，按 CAD 惯例视为 mm）。"""
    preset = _resolve_material(material)
    p = Path(stl_path)
    node_name = validate_name(name, fallback=p.stem or "part")
    mesh = load_mesh_arrays(p, expected_suffixes=frozenset({".stl"}))
    if include_mtl and not mtl_basename:
        mtl_basename = f"{node_name}{MTL_EXTENSION}"
    res = _assemble_obj(mesh, name=node_name, preset=preset, include_mtl=include_mtl, mtl_basename=mtl_basename)
    _check_output_size(len(res.obj), "obj")
    return res


def export_obj(
    source_path: str | Path,
    *,
    name: str | None = None,
    material: str | None = DEFAULT_MATERIAL,
    linear_tolerance_mm: float = DEFAULT_LINEAR_TOLERANCE_MM,
    angular_tolerance_rad: float = DEFAULT_ANGULAR_TOLERANCE_RAD,
    include_mtl: bool = False,
    mtl_basename: str | None = None,
) -> ObjExportResult:
    """按后缀分派：``.step/.stp`` → STEP 三角化；``.stl`` → STL 网格。"""
    suffix = Path(str(source_path)).suffix.lower()
    if suffix in STEP_SUFFIXES:
        return export_obj_from_step(
            source_path,
            name=name,
            material=material,
            linear_tolerance_mm=linear_tolerance_mm,
            angular_tolerance_rad=angular_tolerance_rad,
            include_mtl=include_mtl,
            mtl_basename=mtl_basename,
        )
    if suffix == ".stl":
        if linear_tolerance_mm != DEFAULT_LINEAR_TOLERANCE_MM or angular_tolerance_rad != DEFAULT_ANGULAR_TOLERANCE_RAD:
            raise ExportFormatError(
                "INVALID_PARAMETER",
                "linear_tolerance_mm / angular_tolerance_rad apply to STEP input only (STL is already a mesh)",
            )
        return export_obj_from_stl(
            source_path,
            name=name,
            material=material,
            include_mtl=include_mtl,
            mtl_basename=mtl_basename,
        )
    raise ExportFormatError(
        "UNSUPPORTED_FORMAT",
        f"unsupported source format {suffix or '(none)'!r}; supported: {', '.join(sorted(MESH_SOURCE_SUFFIXES))}",
    )


def write_obj_file(out_path: str | Path, source_path: str | Path, **kwargs: Any) -> ObjExportResult:
    """导出并落盘到 ``out_path``（``include_mtl=True`` 时同目录写同名 ``.mtl``）。"""
    out = Path(out_path)
    if kwargs.get("include_mtl") and not kwargs.get("mtl_basename"):
        kwargs["mtl_basename"] = f"{out.stem}{MTL_EXTENSION}"
    result = export_obj(source_path, **kwargs)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(result.obj)
        if result.mtl is not None and kwargs.get("mtl_basename"):
            (out.parent / str(kwargs["mtl_basename"])).write_bytes(result.mtl)
    except OSError as exc:
        raise ExportFormatError("WRITE_FAILED", f"failed to write OBJ file {Path(out).name!r}: {type(exc).__name__}") from None
    return result


__all__ = [
    "MTL_EXTENSION",
    "MTL_MEDIA_TYPE",
    "OBJ_EXTENSION",
    "OBJ_MEDIA_TYPE",
    "OBJ_UP_AXIS",
    "OBJ_UNITS",
    "ObjExportResult",
    "export_obj",
    "export_obj_from_mesh",
    "export_obj_from_step",
    "export_obj_from_stl",
    "write_obj_file",
]
