"""3MF（3D Manufacturing Format ``.3mf``）3D 打印导出：真实网格 → 最小标准 3MF Core 包。

设计边界（诚实、零假几何）：
  * **几何只来自真实输入**：``.step/.stp`` 走 ``build123d.import_step`` +
    ``Shape.tessellate``（默认 0.05 mm / 0.15 rad，与 GLB 导出同源同参）；``.stl``
    走 ``trimesh``；损坏输入 / 空网格 / 越界索引 / NaN 一律结构化 ``ExportFormatError``；
  * **写入器为纯 stdlib**（``zipfile`` + 受控 XML 文本拼装），零新依赖；写出 OPC 包：
      - ``[Content_Types].xml``：``rels`` → ``application/vnd.openxmlformats-package.relationships+xml``，
        ``model`` → ``application/vnd.ms-package.3dmanufacturing-3dmodel+xml``；
      - ``_rels/.rels``：关系类型
        ``http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel`` → ``/3D/3dmodel.model``；
      - ``3D/3dmodel.model``：3MF Core 命名空间
        ``http://schemas.microsoft.com/3dmanufacturing/core/2015/02``，``unit="millimeter"``，
        单个 ``<object type="model">`` 含 ``<mesh>``（vertices/triangle v1 v2 v3，0 起始索引）
        与 ``<build><item objectid="1"/></build>``；
  * **确定性**：zip 条目使用固定时间戳 ``2027-01-01T00:00:00`` + ``ZIP_DEFLATED``，
    同一网格两次导出字节完全相同；
  * **诚实边界**：只写 3MF Core 的最小几何子集 —— **不写材质 / 颜色 / 纹理**
    （Materials & Properties 扩展未实现）、不写多对象/组件/装配、不写 beam lattice /
    slice / production 扩展；单位固定 millimetre；对象名与标题为元数据（不参与几何）；
  * **独立回读**：测试用 ``zipfile`` 解包 + ``xml.etree.ElementTree`` 独立解析 XML，
    校验包结构与命名空间、单位、顶点/三角形计数、索引范围、包围盒误差、有向体积；
    环境有可选 ``lxml`` 时再用 ``trimesh`` 交叉回读。
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence
from xml.sax.saxutils import escape

import numpy as np

from ais.export.geometry_io import (
    GENERATOR,
    MESH_SOURCE_SUFFIXES,
    STEP_SUFFIXES,
    ExportFormatError,
    MeshData,
    load_mesh_arrays,
    load_mesh_from_memory,
    validate_name,
    weld_vertices_exact,
)
from ais.export.glb import (
    DEFAULT_ANGULAR_TOLERANCE_RAD,
    DEFAULT_LINEAR_TOLERANCE_MM,
)

THREEMF_MEDIA_TYPE = "model/3mf"
THREEMF_EXTENSION = ".3mf"
THREEMF_CORE_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
THREEMF_CONTENT_TYPES_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
THREEMF_RELS_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
THREEMF_MODEL_REL_TYPE = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"
THREEMF_MODEL_PART = "3D/3dmodel.model"
THREEMF_CONTENT_TYPES_PART = "[Content_Types].xml"
THREEMF_RELS_PART = "_rels/.rels"
THREEMF_MODEL_CONTENT_TYPE = "application/vnd.ms-package.3dmanufacturing-3dmodel+xml"
THREEMF_RELS_CONTENT_TYPE = "application/vnd.openxmlformats-package.relationships+xml"
THREEMF_MODEL_UNIT = "millimeter"
#: 固定 zip 条目时间戳（保证字节级确定性，不冒充真实生成时刻）。
THREEMF_FIXED_ZIP_DATE = (2027, 1, 1, 0, 0, 0)
THREEMF_FIXED_ZIP_DATE_ISO = "2027-01-01T00:00:00"
THREEMF_ZIP_ENTRIES = (THREEMF_CONTENT_TYPES_PART, THREEMF_RELS_PART, THREEMF_MODEL_PART)


def _fmt(value: float) -> str:
    v = float(value)
    if v == 0.0:
        v = 0.0
    return f"{v:.9g}"


def _xml_attr(value: str) -> str:
    return escape(str(value), {'"': "&quot;", "'": "&apos;"})


@dataclass(frozen=True)
class ThreeMfExportResult:
    """一次 3MF 导出：``threemf`` 为完整 OPC zip 字节。"""

    threemf: bytes
    metadata: dict[str, Any]

    @property
    def byte_length(self) -> int:
        return len(self.threemf)

    def to_metadata(self) -> dict[str, Any]:
        return dict(self.metadata)


# --------------------------------------------------------------------------- #
# 包内三份 XML
# --------------------------------------------------------------------------- #
def _content_types_xml() -> bytes:
    text = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Types xmlns="{THREEMF_CONTENT_TYPES_NS}">'
        '<Default Extension="rels" ContentType="'
        + THREEMF_RELS_CONTENT_TYPE
        + '"/>'
        '<Default Extension="model" ContentType="'
        + THREEMF_MODEL_CONTENT_TYPE
        + '"/>'
        "</Types>\n"
    )
    return text.encode("utf-8")


def _rels_xml() -> bytes:
    text = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Relationships xmlns="{THREEMF_RELS_NS}">'
        f'<Relationship Target="/{THREEMF_MODEL_PART}" Id="rel0" Type="{THREEMF_MODEL_REL_TYPE}"/>'
        "</Relationships>\n"
    )
    return text.encode("utf-8")


def _model_xml(
    *,
    name: str,
    title: str,
    vertices: np.ndarray,
    faces: np.ndarray,
) -> bytes:
    v = vertices
    f = faces
    parts: list[str] = []
    parts.append('<?xml version="1.0" encoding="UTF-8"?>\n')
    parts.append(
        f'<model unit="{THREEMF_MODEL_UNIT}" xml:lang="en-US" xmlns="{THREEMF_CORE_NS}">\n'
    )
    parts.append(f"  <metadata name=\"Title\">{escape(title)}</metadata>\n")
    parts.append(f"  <metadata name=\"Application\">{escape(GENERATOR)} (ais.export.threemf)</metadata>\n")
    parts.append(
        "  <metadata name=\"Description\">"
        + escape(
            "Minimal 3MF Core geometry (single mesh, millimetre). "
            "No materials, colors, textures or extensions are written."
        )
        + "</metadata>\n"
    )
    parts.append("  <resources>\n")
    parts.append(f'    <object id="1" type="model" name="{_xml_attr(name)}">\n')
    parts.append("      <mesh>\n")
    parts.append("        <vertices>\n")
    for x, y, z in v:
        parts.append(f'          <vertex x="{_fmt(x)}" y="{_fmt(y)}" z="{_fmt(z)}"/>\n')
    parts.append("        </vertices>\n")
    parts.append("        <triangles>\n")
    for a, b, c in f:
        parts.append(f'          <triangle v1="{int(a)}" v2="{int(b)}" v3="{int(c)}"/>\n')
    parts.append("        </triangles>\n")
    parts.append("      </mesh>\n")
    parts.append("    </object>\n")
    parts.append("  </resources>\n")
    parts.append("  <build>\n")
    parts.append('    <item objectid="1"/>\n')
    parts.append("  </build>\n")
    parts.append("</model>\n")
    return "".join(parts).encode("utf-8")


def _zip_bytes(entries: Sequence[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for arcname, data in entries:
            zi = zipfile.ZipInfo(arcname, date_time=THREEMF_FIXED_ZIP_DATE)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o644 << 16
            zf.writestr(zi, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return buf.getvalue()


def _assemble_3mf(mesh: MeshData, *, name: str, title: str) -> ThreeMfExportResult:
    if mesh.face_count == 0 or mesh.vertex_count == 0:  # pragma: no cover - 上游已拦
        raise ExportFormatError("EMPTY_MESH", "mesh has no triangles")
    source_vertices = mesh.vertex_count
    vertices, faces = weld_vertices_exact(mesh.vertices_mm, mesh.faces)
    ct = _content_types_xml()
    rels = _rels_xml()
    model = _model_xml(name=name, title=title, vertices=vertices, faces=faces)
    for arcname, data in ((THREEMF_CONTENT_TYPES_PART, ct), (THREEMF_RELS_PART, rels), (THREEMF_MODEL_PART, model)):
        if not data or b"\x00" in data:
            raise ExportFormatError("EXPORT_FAILED", f"invalid XML payload for {arcname!r}")
    package = _zip_bytes(
        [
            (THREEMF_CONTENT_TYPES_PART, ct),
            (THREEMF_RELS_PART, rels),
            (THREEMF_MODEL_PART, model),
        ]
    )
    from ais.export.geometry_io import MAX_OUTPUT_BYTES

    if len(package) > MAX_OUTPUT_BYTES:  # pragma: no cover - 防御
        raise ExportFormatError(
            "MESH_TOO_LARGE",
            f"3MF output exceeds {MAX_OUTPUT_BYTES} bytes limit",
            bytes=len(package),
            limit=MAX_OUTPUT_BYTES,
        )

    metadata: dict[str, Any] = {
        "ok": True,
        "module": "threemf_export",
        "format": "3MF (3D Manufacturing Format, Core minimal package)",
        "threemf": {
            "bytes": len(package),
            "sha256": hashlib.sha256(package).hexdigest(),
            "media_type": THREEMF_MEDIA_TYPE,
            "entries": list(THREEMF_ZIP_ENTRIES),
            "entry_bytes": {
                THREEMF_CONTENT_TYPES_PART: len(ct),
                THREEMF_RELS_PART: len(rels),
                THREEMF_MODEL_PART: len(model),
            },
            "compression": "ZIP_DEFLATED",
            "fixed_zip_timestamp": THREEMF_FIXED_ZIP_DATE_ISO,
        },
        "mesh": {
            "vertices": int(vertices.shape[0]),
            "triangles": int(faces.shape[0]),
            "source_vertices": source_vertices,
            "source_triangles": mesh.face_count + mesh.degenerate_dropped,
            "degenerate_triangles_dropped": mesh.degenerate_dropped,
            "vertex_welding": "exact float64 coordinate equality (OCCT per-face vertex copies merged)",
            "name": name,
            "title": title,
        },
        "bbox_source_mm": mesh.bbox,
        "units": {
            "model_unit": THREEMF_MODEL_UNIT,
            "note": "3MF <model unit=\"millimeter\">；顶点坐标按 mm 原值写入（未缩放）",
        },
        "axes": {
            "frame": "right-handed (3MF Core convention); CAD Z-up unchanged",
        },
        "spec": {
            "core_namespace": THREEMF_CORE_NS,
            "model_path": THREEMF_MODEL_PART,
            "content_types": THREEMF_CONTENT_TYPES_PART,
            "extensions": [],
            "package": "OPC (Open Packaging Conventions) zip",
        },
        "source": mesh.source_meta,
        "tessellation": mesh.tessellation,
        "honesty": (
            "几何全部来自真实 STEP 三角化 / STL 网格（零假几何、零补面）。仅写 3MF Core 最小"
            "几何子集：单网格对象、毫米单位；未实现 Materials & Properties（材质/颜色/纹理）、"
            "组件/装配、beam lattice、slice、production 扩展。zip 时间戳固定以保证确定性。"
        ),
        "generator": GENERATOR,
    }
    return ThreeMfExportResult(threemf=package, metadata=metadata)


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #
def export_3mf_from_mesh(
    vertices_mm: Sequence[Sequence[float]] | np.ndarray,
    faces: Sequence[Sequence[int]] | np.ndarray,
    *,
    name: str | None = None,
    title: str | None = None,
    source_format: str = "mesh",
    source_name: str | None = None,
) -> ThreeMfExportResult:
    """从内存网格（顶点 mm + 三角形索引）导出 3MF。"""
    node_name = validate_name(name or source_name, fallback="mesh")
    mesh = load_mesh_from_memory(vertices_mm, faces, source_format=source_format, source_name=source_name)
    return _assemble_3mf(mesh, name=node_name, title=title or node_name)


def export_3mf_from_step(
    step_path: str | Path,
    *,
    name: str | None = None,
    title: str | None = None,
    linear_tolerance_mm: float = DEFAULT_LINEAR_TOLERANCE_MM,
    angular_tolerance_rad: float = DEFAULT_ANGULAR_TOLERANCE_RAD,
) -> ThreeMfExportResult:
    """从真实 STEP 文件导出 3MF（build123d/OCCT 三角化；源单位 mm）。"""
    p = Path(step_path)
    node_name = validate_name(name, fallback=p.stem or "part")
    mesh = load_mesh_arrays(
        p,
        linear_tolerance_mm=linear_tolerance_mm,
        angular_tolerance_rad=angular_tolerance_rad,
        expected_suffixes=STEP_SUFFIXES,
    )
    return _assemble_3mf(mesh, name=node_name, title=title or node_name)


def export_3mf_from_stl(
    stl_path: str | Path,
    *,
    name: str | None = None,
    title: str | None = None,
) -> ThreeMfExportResult:
    """从真实 STL 网格文件导出 3MF（STL 无单位，按 CAD 惯例视为 mm）。"""
    p = Path(stl_path)
    node_name = validate_name(name, fallback=p.stem or "part")
    mesh = load_mesh_arrays(p, expected_suffixes=frozenset({".stl"}))
    return _assemble_3mf(mesh, name=node_name, title=title or node_name)


def export_3mf(
    source_path: str | Path,
    *,
    name: str | None = None,
    title: str | None = None,
    linear_tolerance_mm: float = DEFAULT_LINEAR_TOLERANCE_MM,
    angular_tolerance_rad: float = DEFAULT_ANGULAR_TOLERANCE_RAD,
) -> ThreeMfExportResult:
    """按后缀分派：``.step/.stp`` → STEP 三角化；``.stl`` → STL 网格。"""
    suffix = Path(str(source_path)).suffix.lower()
    if suffix in STEP_SUFFIXES:
        return export_3mf_from_step(
            source_path,
            name=name,
            title=title,
            linear_tolerance_mm=linear_tolerance_mm,
            angular_tolerance_rad=angular_tolerance_rad,
        )
    if suffix == ".stl":
        if linear_tolerance_mm != DEFAULT_LINEAR_TOLERANCE_MM or angular_tolerance_rad != DEFAULT_ANGULAR_TOLERANCE_RAD:
            raise ExportFormatError(
                "INVALID_PARAMETER",
                "linear_tolerance_mm / angular_tolerance_rad apply to STEP input only (STL is already a mesh)",
            )
        return export_3mf_from_stl(source_path, name=name, title=title)
    raise ExportFormatError(
        "UNSUPPORTED_FORMAT",
        f"unsupported source format {suffix or '(none)'!r}; supported: {', '.join(sorted(MESH_SOURCE_SUFFIXES))}",
    )


def write_3mf_file(out_path: str | Path, source_path: str | Path, **kwargs: Any) -> ThreeMfExportResult:
    """导出并落盘到 ``out_path``（返回原始导出结果）。"""
    result = export_3mf(source_path, **kwargs)
    out = Path(out_path)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(result.threemf)
    except OSError:
        raise ExportFormatError("WRITE_FAILED", f"failed to write 3MF file {Path(out).name!r}") from None
    return result


__all__ = [
    "THREEMF_CONTENT_TYPES_NS",
    "THREEMF_CONTENT_TYPES_PART",
    "THREEMF_CORE_NS",
    "THREEMF_EXTENSION",
    "THREEMF_FIXED_ZIP_DATE",
    "THREEMF_FIXED_ZIP_DATE_ISO",
    "THREEMF_MEDIA_TYPE",
    "THREEMF_MODEL_PART",
    "THREEMF_MODEL_REL_TYPE",
    "THREEMF_MODEL_UNIT",
    "THREEMF_RELS_NS",
    "THREEMF_RELS_PART",
    "THREEMF_ZIP_ENTRIES",
    "ThreeMfExportResult",
    "export_3mf",
    "export_3mf_from_mesh",
    "export_3mf_from_step",
    "export_3mf_from_stl",
    "write_3mf_file",
]
