"""IGES（``.igs`` / ``.iges``）B-rep 导出：真实 STEP 实体 → 标准 IGES 5.3 五段文件。

设计边界（诚实、零假几何、可用性真实探测）：
  * **后端**：仓内既有 ``build123d`` 依赖链里的 OCCT（``nanocct.IGESControl``，
    Open CASCADE IGES processor）。导出前用 ``probe_iges_backend()`` 真实探测；
    后端不可用时导出函数抛 ``EXPORT_BACKEND_UNAVAILABLE``（API 503），**绝不写假文件**；
  * **真实 B-rep**：``build123d.import_step`` 读入真实 STEP 实体后，用
    ``IGESControl_Writer("MM", 1)`` 以 **BRep 模式（mode=1，MSBO 186 实体 + 510 面 + 190 平面 /
    192 圆柱面 / 110 直线 / 100 圆弧 等解析几何实体，非 106 三角网格）**
    写出，单位 flag=2/``MM``；保留解析平面/圆柱等精确 B-rep 曲面（不是网格近似）；
  * **五段校验**：写出后自行按 80 列定长记录解析 ``S`` / ``G`` / ``D`` / ``P`` / ``T``
    五段，核对 T 段声明的段行数与实际一致、D 段成对、实体类型计数（含 186 MSBO）；
  * **确定性**：OCCT 会在 G 段写入当前日期时间（``15HYYYYMMDD.HHMMSS``）；本模块写完后
    仅把 G 段的该字段规范化为固定参考时间 ``20270101.000000``（等长替换，不改几何），
    元数据如实记录 ``timestamp_normalized``；
  * **真实回读**：``read_iges_metrics`` 用 ``IGESControl_Reader`` 读回 →
    ``TransferRoots`` → ``OneShape`` → ``build123d.Compound`` 实测包围盒、体积、面数、
    实体数、``is_valid``；测试另以 OCCT reader 直接回读并对比源 STEP 的 B-rep 实测值；
  * **诚实边界**：只支持 STEP B-rep 源（STL 网格不能反推 B-rep，明确拒绝）；IGES 为传统
    交换格式，本导出只写几何（不带 PMI/颜色/图层/装配结构名）；不含 OCCT 以外的 IGES 变体。
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ais.export.geometry_io import (
    GENERATOR,
    STEP_SUFFIXES,
    ExportFormatError,
    check_source_file,
    file_meta,
    validate_name,
)

IGES_MEDIA_TYPE = "model/iges"
IGES_EXTENSIONS = (".igs", ".iges")
IGES_DEFAULT_EXTENSION = ".igs"
IGES_UNITS = "MM"
IGES_WRITER_MODE = 1  # BRep (MSBO 186) mode
IGES_REFERENCE_DATE = "20270101.000000"
_IGES_DATE_RE = re.compile(r"15H\d{8}\.\d{6}")
_IGES_T_LINE_RE = re.compile(r"^S\s*(\d+)G\s*(\d+)D\s*(\d+)P\s*(\d+)")
_IGES_LINE_COLUMNS = 80

BACKEND_UNAVAILABLE_REASON = "occt_iges_backend_unavailable"


@dataclass(frozen=True)
class IgesExportResult:
    """一次 IGES 导出：``iges`` 为完整 ASCII 文本字节。"""

    iges: bytes
    metadata: dict[str, Any]

    @property
    def byte_length(self) -> int:
        return len(self.iges)

    def to_metadata(self) -> dict[str, Any]:
        return dict(self.metadata)


# --------------------------------------------------------------------------- #
# 后端探测
# --------------------------------------------------------------------------- #
def probe_iges_backend() -> dict[str, Any]:
    """真实探测本机 OCCT IGES 后端（只读 import/实例化，不写文件、不外呼）。"""
    reasons: list[str] = []
    try:
        from nanocct.IGESControl import IGESControl_Reader, IGESControl_Writer  # type: ignore
    except Exception:  # noqa: BLE001 - 缺后端 → 诚实不可用
        return {
            "available": False,
            "backend": None,
            "reasons": [BACKEND_UNAVAILABLE_REASON],
            "write_mode": None,
            "units": None,
        }
    try:
        import build123d  # type: ignore  # noqa: F401
    except Exception:  # noqa: BLE001
        reasons.append("build123d_unavailable")
    writer_ok = False
    try:
        IGESControl_Writer(IGES_UNITS, IGES_WRITER_MODE)  # 仅实例化，不写文件
        writer_ok = hasattr(IGESControl_Writer, "AddShape") and hasattr(IGESControl_Writer, "Write")
        reader_ok = hasattr(IGESControl_Reader, "ReadFile") and hasattr(IGESControl_Reader, "OneShape")
        if not (writer_ok and reader_ok):
            reasons.append("occt_iges_api_incomplete")
    except Exception:  # noqa: BLE001
        reasons.append("occt_iges_writer_init_failed")
    available = not reasons
    return {
        "available": available,
        "backend": "nanocct.IGESControl (Open CASCADE IGES processor)" if available else None,
        "reasons": reasons,
        "write_mode": "BRep / MSBO 186 (mode=1)" if available else None,
        "units": IGES_UNITS if available else None,
    }


def _require_backend() -> dict[str, Any]:
    probe = probe_iges_backend()
    if not probe["available"]:
        raise ExportFormatError(
            "EXPORT_BACKEND_UNAVAILABLE",
            "OCCT IGES backend is not available in this installation; no IGES file was written",
            reasons=list(probe["reasons"]),
        )
    return probe


# --------------------------------------------------------------------------- #
# 五段结构解析（自检 + 元数据）
# --------------------------------------------------------------------------- #
def inspect_iges_text(text: str) -> dict[str, Any]:
    """按 80 列定长记录解析 IGES ``S`` / ``G`` / ``D`` / ``P`` / ``T`` 五段。"""
    lines = text.splitlines()
    sections = {"S": 0, "G": 0, "D": 0, "P": 0, "T": 0}
    bad_length = 0
    terminator = None
    d_lines: list[str] = []
    for line in lines:
        if len(line) < 73:
            bad_length += 1
            continue
        letter = line[72]
        if letter not in sections:
            bad_length += 1
            continue
        sections[letter] += 1
        if letter == "D":
            d_lines.append(line)
        elif letter == "T":
            terminator = line
    declared: dict[str, int] | None = None
    if terminator is not None:
        m = _IGES_T_LINE_RE.match(terminator)
        if m:
            declared = {
                "S": int(m.group(1)),
                "G": int(m.group(2)),
                "D": int(m.group(3)),
                "P": int(m.group(4)),
            }
    entity_types: dict[str, int] = {}
    if len(d_lines) % 2 == 0:
        for i in range(0, len(d_lines), 2):
            head = d_lines[i][0:8].strip()
            try:
                code = str(int(head))
            except ValueError:
                continue
            entity_types[code] = entity_types.get(code, 0) + 1
    return {
        "sections": sections,
        "declared_by_terminator": declared,
        "entity_types": entity_types,
        "total_lines": len(lines),
        "malformed_lines": bad_length,
        "terminator_present": terminator is not None,
    }


def _normalize_timestamp(raw: bytes) -> tuple[bytes, int]:
    """只规范化 G 段日期时间字段为固定参考值（等长替换，保持 80 列与几何不变）。"""
    text = raw.decode("latin-1")
    out_lines: list[str] = []
    replaced = 0
    for line in text.split("\n"):
        if len(line) >= 73 and line[72] == "G":
            new_line, n = _IGES_DATE_RE.subn(f"15H{IGES_REFERENCE_DATE}", line)
            replaced += n
            out_lines.append(new_line)
        else:
            out_lines.append(line)
    return "\n".join(out_lines).encode("latin-1"), replaced


# --------------------------------------------------------------------------- #
# 导出
# --------------------------------------------------------------------------- #
def _shape_metrics(shape: Any) -> dict[str, Any]:
    bb = shape.bounding_box()
    size = [float(bb.size.X), float(bb.size.Y), float(bb.size.Z)]
    lo = [float(bb.min.X), float(bb.min.Y), float(bb.min.Z)]
    hi = [float(bb.max.X), float(bb.max.Y), float(bb.max.Z)]
    try:
        solid_list = list(shape.solids())
    except Exception:  # noqa: BLE001
        solid_list = []
    solids = int(len(solid_list))
    try:
        # 注意：build123d.Compound(TopoDS_Compound) 的 .volume 对包装后的复合体可能为 0，
        # 回读时必须按子实体求和（每个 Solid.volume 为真实 B-rep 体积）。
        volume = float(sum(float(s.volume) for s in solid_list)) if solid_list else float(shape.volume)
    except Exception:  # noqa: BLE001 - 非闭合壳体时无体积
        volume = 0.0
    try:
        faces = int(len(shape.faces()))
    except Exception:  # noqa: BLE001
        faces = 0
    try:
        is_valid = bool(shape.is_valid)
    except Exception:  # noqa: BLE001
        is_valid = False
    return {
        "bbox_source_mm": {"min": lo, "max": hi, "size": size},
        "faces": faces,
        "solids": solids,
        "volume_mm3": volume,
        "is_valid": is_valid,
    }


def export_iges_from_step(
    step_path: str | Path,
    *,
    name: str | None = None,
) -> IgesExportResult:
    """真实 STEP B-rep → 标准 IGES（MM，BRep 模式）；无法导出时结构化报错。"""
    probe = _require_backend()
    p = check_source_file(step_path)
    if p.suffix.lower() not in STEP_SUFFIXES:
        raise ExportFormatError(
            "UNSUPPORTED_FORMAT",
            "IGES export requires a STEP B-rep source (.step/.stp); mesh formats (STL) are not supported",
        )
    node_name = validate_name(name, fallback=p.stem or "part")
    import build123d as bd  # type: ignore
    from nanocct.IGESControl import IGESControl_Writer  # type: ignore

    try:
        shape = bd.import_step(str(p))
    except Exception as exc:  # noqa: BLE001
        raise ExportFormatError(
            "GEOMETRY_LOAD_FAILED",
            f"failed to load STEP file {p.name!r}: {type(exc).__name__}",
        ) from None
    try:
        face_count = len(shape.faces()) if shape is not None else 0
    except Exception:  # noqa: BLE001
        face_count = 0
    if face_count == 0:
        raise ExportFormatError(
            "GEOMETRY_LOAD_FAILED",
            f"failed to load STEP file {p.name!r}: no B-rep faces (corrupt or non-solid STEP)",
        )
    source_metrics = _shape_metrics(shape)

    writer = IGESControl_Writer(IGES_UNITS, IGES_WRITER_MODE)
    try:
        added = bool(writer.AddShape(shape.wrapped))
        if not added:
            raise ExportFormatError("EXPORT_FAILED", f"OCCT IGES writer rejected the shape from {p.name!r}")
        writer.ComputeModel()
        with tempfile.TemporaryDirectory(prefix="ais-iges-") as td:
            tmp_path = Path(td) / "part.igs"
            ok = bool(writer.Write(str(tmp_path)))
            if not ok or not tmp_path.is_file():
                raise ExportFormatError("EXPORT_FAILED", f"OCCT IGES writer failed to produce a file for {p.name!r}")
            raw = tmp_path.read_bytes()
    except ExportFormatError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ExportFormatError("EXPORT_FAILED", f"OCCT IGES writer error: {type(exc).__name__}") from None
    if not raw:
        raise ExportFormatError("EXPORT_FAILED", "OCCT IGES writer produced an empty file")

    normalized, replaced = _normalize_timestamp(raw)
    structure = inspect_iges_text(normalized.decode("latin-1"))
    declared = structure["declared_by_terminator"]
    if not structure["terminator_present"] or declared is None:
        raise ExportFormatError("EXPORT_FAILED", "IGES terminator (T) section missing or malformed")
    for letter in ("S", "G", "D", "P"):
        if declared[letter] != structure["sections"][letter]:
            raise ExportFormatError(
                "EXPORT_FAILED",
                f"IGES {letter} section line count mismatch vs terminator declaration",
                declared=declared[letter],
                actual=structure["sections"][letter],
            )
    if structure["malformed_lines"] or structure["sections"]["D"] % 2 != 0:
        raise ExportFormatError("EXPORT_FAILED", "IGES output has malformed 80-column records")

    metadata: dict[str, Any] = {
        "ok": True,
        "module": "iges_export",
        "format": "IGES 5.3 (.igs/.iges), B-rep (MSBO solid)",
        "iges": {
            "bytes": len(normalized),
            "sha256": hashlib.sha256(normalized).hexdigest(),
            "media_type": IGES_MEDIA_TYPE,
            "encoding": "ascii (IGES 80-column fixed records)",
            "total_lines": structure["total_lines"],
            "sections": structure["sections"],
            "entity_types": structure["entity_types"],
            "terminator_declared": declared,
            "units": IGES_UNITS,
            "writer_mode": "BRep / MSBO 186 (mode=1)",
            "timestamp_normalized_to": IGES_REFERENCE_DATE,
            "timestamp_fields_replaced": replaced,
            "raw_occt_bytes": len(raw),
        },
        "brep_source": {
            **source_metrics,
            "name": node_name,
        },
        "bbox_source_mm": source_metrics["bbox_source_mm"],
        "units": {
            "unit": "mm",
            "global_section_unit_flag": 2,
            "global_section_unit_name": IGES_UNITS,
        },
        "backend": probe,
        "source": file_meta(p, "step"),
        "honesty": (
            "几何来自真实 STEP B-rep（build123d/OCCT 读入），由 OCCT IGESControl_Writer 以 MM/BRep "
            "模式写出解析曲面（非网格）；只写几何，无 PMI/颜色/图层/装配结构。G 段日期时间字段"
            "已等长规范化为固定参考时间以保证字节确定性。"
        ),
        "generator": GENERATOR,
    }
    return IgesExportResult(iges=normalized, metadata=metadata)


def export_iges(source_path: str | Path, *, name: str | None = None) -> IgesExportResult:
    """IGES 只支持 STEP B-rep 源；其它后缀明确拒绝。"""
    suffix = Path(str(source_path)).suffix.lower()
    if suffix not in STEP_SUFFIXES:
        raise ExportFormatError(
            "UNSUPPORTED_FORMAT",
            "IGES export requires a STEP B-rep source (.step/.stp); mesh formats (STL) are not supported",
        )
    return export_iges_from_step(source_path, name=name)


def write_iges_file(out_path: str | Path, source_path: str | Path, **kwargs: Any) -> IgesExportResult:
    """导出并落盘到 ``out_path``。"""
    result = export_iges(source_path, **kwargs)
    out = Path(out_path)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(result.iges)
    except OSError:
        raise ExportFormatError("WRITE_FAILED", f"failed to write IGES file {Path(out).name!r}") from None
    return result


# --------------------------------------------------------------------------- #
# 真实回读（OCCT IGESControl_Reader + build123d）
# --------------------------------------------------------------------------- #
def read_iges_metrics(source: str | Path | bytes, *, filename: str = "part.igs") -> dict[str, Any]:
    """用 OCCT ``IGESControl_Reader`` 真实回读 IGES 并实测 B-rep 指标。"""
    _require_backend()
    import build123d as bd  # type: ignore
    from nanocct.IFSelect import IFSelect_ReturnStatus  # type: ignore
    from nanocct.IGESControl import IGESControl_Reader  # type: ignore

    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        if isinstance(source, (bytes, bytearray)):
            tmp_dir = tempfile.TemporaryDirectory(prefix="ais-iges-read-")
            path = Path(tmp_dir.name) / Path(filename).name
            path.write_bytes(bytes(source))
        else:
            path = Path(source)
        reader = IGESControl_Reader()
        status = reader.ReadFile(str(path))
        ok_load = status == IFSelect_ReturnStatus.IFSelect_RetDone
        if not ok_load:
            raise ExportFormatError("GEOMETRY_LOAD_FAILED", f"failed to load IGES file {path.name!r}")
        roots = int(reader.NbRootsForTransfer())
        transferred = int(reader.TransferRoots())
        nb_shapes = int(reader.NbShapes())
        sh = reader.OneShape()
        if sh is None or nb_shapes == 0:
            raise ExportFormatError("GEOMETRY_LOAD_FAILED", f"IGES file {path.name!r} contained no transferable shapes")
        compound = bd.Compound(sh)
        metrics = _shape_metrics(compound)
        return {
            "ok": True,
            "loader": "OCCT IGESControl_Reader + build123d.Compound",
            "roots": roots,
            "transferred": transferred,
            "shapes": nb_shapes,
            **metrics,
        }
    finally:
        if tmp_dir is not None:
            tmp_dir.cleanup()


__all__ = [
    "BACKEND_UNAVAILABLE_REASON",
    "IGES_DEFAULT_EXTENSION",
    "IGES_EXTENSIONS",
    "IGES_MEDIA_TYPE",
    "IGES_REFERENCE_DATE",
    "IGES_UNITS",
    "IgesExportResult",
    "export_iges",
    "export_iges_from_step",
    "inspect_iges_text",
    "probe_iges_backend",
    "read_iges_metrics",
    "write_iges_file",
]
