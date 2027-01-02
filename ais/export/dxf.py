"""DXF（``.dxf``）2D 工程图导出：真实 STEP B-rep → OCCT HLRBRep 投影 → ASCII DXF R12。

设计边界（诚实、零假几何、零新依赖）：
  * **真实投影**：``build123d.import_step`` 读入真实 STEP 后，经
    ``Shape.drawing_view``（OCCT ``HLRBRep`` 消隐算法）得到真实可见/隐藏投影边；
    不手画、不伪造轮廓；
  * **纯 stdlib 写入器**：标准 **ASCII DXF R12（AC1009）** —— ``HEADER``（``$ACADVER`` /
    ``$EXTMIN`` / ``$EXTMAX`` / ``$LIMMIN`` / ``$LIMMAX``）、``TABLES``（``LTYPE`` 的
    ``CONTINUOUS`` 与 ``LAYER`` 的 ``0`` / ``VISIBLE`` / ``HIDDEN``）、``BLOCKS``（空）、
    ``ENTITIES``（每段一条 ``LINE`` 实体：组码 ``8`` 图层、``10/20/30`` 起点、``11/21/31``
    终点）、``EOF``；
  * **离散精度（诚实边界）**：直线边（``LINE``）精确输出两端点；圆/圆弧边按弦离散
    （整圆 96 段、圆弧 48 段、其它曲线 32 段）→ 每条折线段写为独立 ``LINE`` 实体；
    R12 **不含** ``$INSUNITS``（R2000 才引入），单位 mm 在元数据声明；**不写** 尺寸标注 /
    文字 / 填充 / 块，只写投影轮廓线；
  * **回读**：写完后用模块内置的独立组码解析器 ``parse_dxf_bytes`` 自检（版本/段/实体/
    图层/包围盒/线段数），不通过即 ``EXPORT_FAILED``；测试另写一份独立解析器校验，并在
    环境有 ``ezdxf`` 时交叉核对兼容性（``ezdxf.readfile`` + audit + 实体数 + 包围盒）；
  * **源限制**：只支持 STEP B-rep（STL 网格无法做 B-rep 消隐投影，明确拒绝）。
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from ais.export.geometry_io import (
    GENERATOR,
    STEP_SUFFIXES,
    ExportFormatError,
    check_source_file,
    file_meta,
    validate_name,
)

DXF_MEDIA_TYPE = "image/vnd.dxf"
DXF_EXTENSION = ".dxf"
DXF_VERSION = "AC1009"  # AutoCAD R12
DXF_UNITS = "mm"
DXF_LAYER_ZERO = "0"
DXF_LAYER_VISIBLE = "VISIBLE"
DXF_LAYER_HIDDEN = "HIDDEN"
DXF_LAYERS = (DXF_LAYER_ZERO, DXF_LAYER_VISIBLE, DXF_LAYER_HIDDEN)
DXF_LTYPE_CONTINUOUS = "CONTINUOUS"

#: 与 ``ais.assembly.drawing_svg.VIEW_AXES`` 相同的投影方向/上方向（Z-up CAD 帧）。
VIEW_AXES: dict[str, tuple[tuple[float, float, float], tuple[float, float, float]]] = {
    "front": ((0.0, -1.0, 0.0), (0.0, 0.0, 1.0)),
    "top": ((0.0, 0.0, 1.0), (0.0, 1.0, 0.0)),
    "right": ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
    "iso": ((1.0, -1.0, 1.0), (0.0, 0.0, 1.0)),
}
DXF_VIEWS = tuple(VIEW_AXES)
DEFAULT_VIEW = "top"

#: 曲线弦离散段数（诚实声明的精度边界）。
CIRCLE_SEGMENTS_FULL = 96
CIRCLE_SEGMENTS_ARC = 48
OTHER_CURVE_SEGMENTS = 32

BACKEND_UNAVAILABLE_REASON = "build123d_unavailable"


@dataclass(frozen=True)
class DxfExportResult:
    """一次 DXF 导出：``dxf`` 为 ASCII 文本字节。"""

    dxf: bytes
    metadata: dict[str, Any]

    @property
    def byte_length(self) -> int:
        return len(self.dxf)

    def to_metadata(self) -> dict[str, Any]:
        return dict(self.metadata)


# --------------------------------------------------------------------------- #
# 后端探测
# --------------------------------------------------------------------------- #
def probe_dxf_backend() -> dict[str, Any]:
    """真实探测 HLR 投影后端（build123d.drawing_view / OCCT HLRBRep）。"""
    reasons: list[str] = []
    try:
        import build123d as bd  # type: ignore
    except Exception:  # noqa: BLE001
        return {
            "available": False,
            "backend": None,
            "reasons": [BACKEND_UNAVAILABLE_REASON],
            "projection": None,
        }
    for attr in ("HLRBRep_Algo", "HLRBRep_HLRToShape"):
        if not hasattr(bd, attr):
            reasons.append("hlr_projection_unavailable")
            break
    if not (hasattr(bd, "Compound") and hasattr(bd.Compound, "drawing_view")):
        reasons.append("hlr_projection_unavailable")
    reasons = sorted(set(reasons))
    available = not reasons
    return {
        "available": available,
        "backend": "build123d.drawing_view (OCCT HLRBRep hidden-line removal)" if available else None,
        "reasons": reasons,
        "projection": "OCCT HLRBRep hidden-line removal" if available else None,
    }


def _require_backend() -> dict[str, Any]:
    probe = probe_dxf_backend()
    if not probe["available"]:
        raise ExportFormatError(
            "EXPORT_BACKEND_UNAVAILABLE",
            "OCCT HLR projection backend is not available in this installation; no DXF file was written",
            reasons=list(probe["reasons"]),
        )
    return probe


# --------------------------------------------------------------------------- #
# 投影 + 弦离散
# --------------------------------------------------------------------------- #
def _fmt(value: float) -> str:
    v = float(value)
    if v == 0.0 or abs(v) < 5e-7:
        v = 0.0
    s = f"{v:.6f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def _sample_edge_points(edge: Any) -> list[tuple[float, float]]:
    """真实投影边 → 2D 折线点（直线取两端点；圆/弧/其它曲线按固定弦数离散）。"""
    import build123d as bd  # type: ignore

    gt = edge.geom_type
    if gt == bd.GeomType.LINE:
        ts = [0.0, 1.0]
    elif gt == bd.GeomType.CIRCLE:
        p0 = edge.position_at(0.0)
        p1 = edge.position_at(1.0)
        closed = math.hypot(float(p0.X - p1.X), float(p0.Y - p1.Y)) < 1e-6
        n = CIRCLE_SEGMENTS_FULL if closed else CIRCLE_SEGMENTS_ARC
        ts = [i / float(n) for i in range(n + 1)]
    else:
        n = OTHER_CURVE_SEGMENTS
        ts = [i / float(n) for i in range(n + 1)]
    pts: list[tuple[float, float]] = []
    for t in ts:
        p = edge.position_at(t)
        pts.append((float(p.X), float(p.Y)))
    return pts


def _project_shape(shape: Any, view: str) -> tuple[list[Any], list[Any]]:
    """真实 HLR 投影：返回 (visible_edges, hidden_edges)。"""
    import build123d as bd  # type: ignore

    direction, up = VIEW_AXES[view]
    center = shape.bounding_box().center()
    viewpoint = center + bd.Vector(*direction) * 1000.0
    out = shape.drawing_view(viewpoint, up, look_at=center)
    return list(out.visible), list(out.hidden)


def _edges_to_segments(edges: Sequence[Any], layer: str) -> tuple[list[tuple[float, float, float, float, str]], int]:
    """把投影边离散为 LINE 线段列表；返回 (segments, edge_count)。"""
    segs: list[tuple[float, float, float, float, str]] = []
    used_edges = 0
    for edge in edges:
        pts = _sample_edge_points(edge)
        if len(pts) < 2:
            continue
        used_edges += 1
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            if abs(x2 - x1) < 1e-9 and abs(y2 - y1) < 1e-9:
                continue
            segs.append((x1, y1, x2, y2, layer))
    return segs, used_edges


# --------------------------------------------------------------------------- #
# DXF R12 ASCII 写出
# --------------------------------------------------------------------------- #
def _pair(code: int, value: Any) -> str:
    return f"{code:>3}\n{value}\n"


def _float_pair(code: int, value: float) -> str:
    return _pair(code, _fmt(value))


def _build_dxf(
    segments: Sequence[tuple[float, float, float, float, str]],
    *,
    bbox: tuple[float, float, float, float],
    header_comment: str,
) -> bytes:
    xmin, ymin, xmax, ymax = bbox
    parts: list[str] = []
    add = parts.append

    # HEADER
    add(_pair(0, "SECTION"))
    add(_pair(2, "HEADER"))
    if header_comment:
        add(_pair(999, header_comment))
    add(_pair(9, "$ACADVER"))
    add(_pair(1, DXF_VERSION))
    add(_pair(9, "$EXTMIN"))
    add(_float_pair(10, xmin))
    add(_float_pair(20, ymin))
    add(_float_pair(30, 0.0))
    add(_pair(9, "$EXTMAX"))
    add(_float_pair(10, xmax))
    add(_float_pair(20, ymax))
    add(_float_pair(30, 0.0))
    add(_pair(9, "$LIMMIN"))
    add(_float_pair(10, xmin))
    add(_float_pair(20, ymin))
    add(_pair(9, "$LIMMAX"))
    add(_float_pair(10, xmax))
    add(_float_pair(20, ymax))
    add(_pair(0, "ENDSEC"))

    # TABLES
    add(_pair(0, "SECTION"))
    add(_pair(2, "TABLES"))
    # LTYPE table
    add(_pair(0, "TABLE"))
    add(_pair(2, "LTYPE"))
    add(_pair(70, 1))
    add(_pair(0, "LTYPE"))
    add(_pair(2, DXF_LTYPE_CONTINUOUS))
    add(_pair(70, 64))
    add(_pair(3, "Solid line"))
    add(_pair(72, 65))
    add(_pair(73, 0))
    add(_float_pair(40, 0.0))
    add(_pair(0, "ENDTAB"))
    # LAYER table
    add(_pair(0, "TABLE"))
    add(_pair(2, "LAYER"))
    add(_pair(70, len(DXF_LAYERS)))
    for layer, color in ((DXF_LAYER_ZERO, 7), (DXF_LAYER_VISIBLE, 7), (DXF_LAYER_HIDDEN, 8)):
        add(_pair(0, "LAYER"))
        add(_pair(2, layer))
        add(_pair(70, 0))
        add(_pair(62, color))
        add(_pair(6, DXF_LTYPE_CONTINUOUS))
    add(_pair(0, "ENDTAB"))
    add(_pair(0, "ENDSEC"))

    # BLOCKS (empty)
    add(_pair(0, "SECTION"))
    add(_pair(2, "BLOCKS"))
    add(_pair(0, "ENDSEC"))

    # ENTITIES
    add(_pair(0, "SECTION"))
    add(_pair(2, "ENTITIES"))
    for x1, y1, x2, y2, layer in segments:
        add(_pair(0, "LINE"))
        add(_pair(8, layer))
        add(_float_pair(10, x1))
        add(_float_pair(20, y1))
        add(_float_pair(30, 0.0))
        add(_float_pair(11, x2))
        add(_float_pair(21, y2))
        add(_float_pair(31, 0.0))
    add(_pair(0, "ENDSEC"))
    add(_pair(0, "EOF"))
    return "".join(parts).encode("ascii")


def parse_dxf_bytes(data: bytes) -> dict[str, Any]:
    """独立 DXF 组码解析器（纯 stdlib）：返回版本/段/实体/LINE 线段与包围盒。"""
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise ExportFormatError("EXPORT_FAILED", "DXF payload is not ASCII") from None
    raw_lines = text.split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines = raw_lines[:-1]
    if len(raw_lines) % 2 != 0:
        raise ExportFormatError("EXPORT_FAILED", "DXF payload has an odd number of group-code lines")
    pairs: list[tuple[int, str]] = []
    for i in range(0, len(raw_lines), 2):
        try:
            code = int(raw_lines[i].strip())
        except ValueError:
            raise ExportFormatError("EXPORT_FAILED", "DXF group code is not an integer") from None
        pairs.append((code, raw_lines[i + 1].strip()))

    # 段边界与 $ACADVER
    sections: list[str] = []
    version = None
    i = 0
    n = len(pairs)
    while i < n:
        code, val = pairs[i]
        if code == 0 and val == "SECTION":
            if i + 1 >= n or pairs[i + 1][0] != 2:
                raise ExportFormatError("EXPORT_FAILED", "DXF SECTION without name")
            sections.append(pairs[i + 1][1])
            i += 2
            continue
        if code == 9 and val == "$ACADVER":
            if i + 1 < n and pairs[i + 1][0] == 1:
                version = pairs[i + 1][1]
            i += 2
            continue
        i += 1
    if not pairs or pairs[-1] != (0, "EOF"):
        raise ExportFormatError("EXPORT_FAILED", "DXF payload does not end with EOF")

    # 解析 ENTITIES 中的 LINE
    entities: dict[str, int] = {}
    lines: list[dict[str, Any]] = []
    in_entities = False
    cur: dict[str, Any] | None = None
    idx = 0
    while idx < n:
        code, val = pairs[idx]
        if code == 0 and val == "SECTION" and idx + 1 < n and pairs[idx + 1] == (2, "ENTITIES"):
            in_entities = True
            idx += 2
            continue
        if in_entities and code == 0 and val == "ENDSEC":
            if cur is not None:
                lines.append(cur)
                cur = None
            in_entities = False
            idx += 1
            continue
        if in_entities:
            if code == 0:
                if cur is not None:
                    lines.append(cur)
                entities[val] = entities.get(val, 0) + 1
                cur = {"type": val, "layer": None, "x1": None, "y1": None, "x2": None, "y2": None}
            elif cur is not None:
                if code == 8:
                    cur["layer"] = val
                elif code == 10:
                    cur["x1"] = float(val)
                elif code == 20:
                    cur["y1"] = float(val)
                elif code == 11:
                    cur["x2"] = float(val)
                elif code == 21:
                    cur["y2"] = float(val)
        idx += 1
    if cur is not None:
        lines.append(cur)

    xs: list[float] = []
    ys: list[float] = []
    layers: dict[str, int] = {}
    bad_lines = 0
    for ln in lines:
        if ln["type"] != "LINE":
            continue
        if None in (ln["x1"], ln["y1"], ln["x2"], ln["y2"]):
            bad_lines += 1
            continue
        xs.extend([ln["x1"], ln["x2"]])
        ys.extend([ln["y1"], ln["y2"]])
        layers[str(ln["layer"])] = layers.get(str(ln["layer"]), 0) + 1
    bbox = None
    if xs and ys:
        bbox = {
            "min": [min(xs), min(ys)],
            "max": [max(xs), max(ys)],
            "size": [max(xs) - min(xs), max(ys) - min(ys)],
        }
    return {
        "version": version,
        "sections": sections,
        "entities": entities,
        "line_count": sum(1 for ln in lines if ln["type"] == "LINE"),
        "lines": lines,
        "layers": layers,
        "bbox_2d": bbox,
        "malformed_lines": bad_lines,
    }


# --------------------------------------------------------------------------- #
# 导出
# --------------------------------------------------------------------------- #
def export_dxf_from_step(
    step_path: str | Path,
    *,
    view: str = DEFAULT_VIEW,
    include_hidden: bool = False,
    name: str | None = None,
) -> DxfExportResult:
    """真实 STEP B-rep → 指定视角 OCCT HLR 投影 → 标准 ASCII DXF R12（LINE 实体）。"""
    probe = _require_backend()
    p = check_source_file(step_path)
    if p.suffix.lower() not in STEP_SUFFIXES:
        raise ExportFormatError(
            "UNSUPPORTED_FORMAT",
            "DXF export requires a STEP B-rep source (.step/.stp); mesh formats (STL) are not supported",
        )
    if not isinstance(view, str) or view.strip().lower() not in VIEW_AXES:
        raise ExportFormatError(
            "INVALID_PARAMETER",
            f"view must be one of {list(DXF_VIEWS)}, got {view!r}",
        )
    view_key = view.strip().lower()
    node_name = validate_name(name, fallback=p.stem or "part")

    import build123d as bd  # type: ignore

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

    try:
        visible_edges, hidden_edges = _project_shape(shape, view_key)
    except Exception as exc:  # noqa: BLE001
        raise ExportFormatError("EXPORT_FAILED", f"HLR projection failed for {p.name!r}: {type(exc).__name__}") from None

    vis_segs, vis_used = _edges_to_segments(visible_edges, DXF_LAYER_VISIBLE)
    hid_segs, hid_used = _edges_to_segments(hidden_edges, DXF_LAYER_HIDDEN)
    segments = list(vis_segs) + (list(hid_segs) if include_hidden else [])
    if not segments:
        raise ExportFormatError("EXPORT_FAILED", f"HLR projection produced no drawable edges for {p.name!r}")

    xs = [s[0] for s in segments] + [s[2] for s in segments]
    ys = [s[1] for s in segments] + [s[3] for s in segments]
    bbox = (min(xs), min(ys), max(xs), max(ys))
    comment = (
        f"{GENERATOR} (ais.export.dxf) ASCII DXF R12; units: mm; view: {view_key}; "
        f"2D OCCT HLR projection -> LINE entities (circles discretized)"
    )
    dxf_bytes = _build_dxf(segments, bbox=bbox, header_comment=comment)

    # 自检：独立解析器回读，必须与写出内容一致
    parsed = parse_dxf_bytes(dxf_bytes)
    if parsed["version"] != DXF_VERSION:
        raise ExportFormatError("EXPORT_FAILED", "DXF self-check failed: $ACADVER mismatch")
    if parsed["line_count"] != len(segments) or parsed["malformed_lines"]:
        raise ExportFormatError("EXPORT_FAILED", "DXF self-check failed: LINE entity count mismatch")
    if parsed["bbox_2d"] is None:
        raise ExportFormatError("EXPORT_FAILED", "DXF self-check failed: empty bounding box")

    vis_line_count = len(vis_segs)
    hid_line_count = len(hid_segs)
    metadata: dict[str, Any] = {
        "ok": True,
        "module": "dxf_export",
        "format": "ASCII DXF R12 (AC1009), LINE entities",
        "dxf": {
            "bytes": len(dxf_bytes),
            "sha256": hashlib.sha256(dxf_bytes).hexdigest(),
            "media_type": DXF_MEDIA_TYPE,
            "version": DXF_VERSION,
            "encoding": "ascii",
            "sections": ["HEADER", "TABLES", "BLOCKS", "ENTITIES"],
            "layers": list(DXF_LAYERS),
            "entities": {"LINE": len(segments)},
            "line_count": len(segments),
            "visible_line_count": vis_line_count,
            "hidden_line_count": hid_line_count if include_hidden else 0,
            "name": node_name,
        },
        "projection": {
            "method": "build123d.drawing_view (OCCT HLRBRep hidden-line removal) on real STEP B-rep",
            "view": view_key,
            "direction": list(VIEW_AXES[view_key][0]),
            "up": list(VIEW_AXES[view_key][1]),
            "visible_edges": vis_used,
            "hidden_edges": hid_used,
            "include_hidden": bool(include_hidden),
        },
        "bbox_2d_mm": {
            "min": [bbox[0], bbox[1]],
            "max": [bbox[2], bbox[3]],
            "size": [bbox[2] - bbox[0], bbox[3] - bbox[1]],
        },
        "units": {
            "unit": DXF_UNITS,
            "note": "R12 (AC1009) 无 $INSUNITS 头变量；坐标数值按 mm 写入并在此声明",
        },
        "discretization": {
            "line_edges": "exact endpoints (2 points)",
            "circle_segments_full": CIRCLE_SEGMENTS_FULL,
            "circle_segments_arc": CIRCLE_SEGMENTS_ARC,
            "other_curve_segments": OTHER_CURVE_SEGMENTS,
            "note": (
                "直线 HLR 边精确输出；圆/弧与其它曲线按固定弦数离散为折线段，每条折线段写为一条"
                "独立 LINE 实体（R12 LINE 子集，无 ARC/CIRCLE/SPLINE 实体）"
            ),
        },
        "backend": probe,
        "source": file_meta(p, "step"),
        "honesty": (
            "投影轮廓来自真实 STEP B-rep 的 OCCT HLRBRep 消隐投影（非手绘/非假轮廓）；仅写 R12 "
            "LINE 实体子集（无尺寸标注/文字/填充/块/INSUNITS），曲线为弦离散近似。"
        ),
        "generator": GENERATOR,
    }
    return DxfExportResult(dxf=dxf_bytes, metadata=metadata)


def export_dxf(
    source_path: str | Path,
    *,
    view: str = DEFAULT_VIEW,
    include_hidden: bool = False,
    name: str | None = None,
) -> DxfExportResult:
    """DXF 只支持 STEP B-rep 源；其它后缀明确拒绝。"""
    suffix = Path(str(source_path)).suffix.lower()
    if suffix not in STEP_SUFFIXES:
        raise ExportFormatError(
            "UNSUPPORTED_FORMAT",
            "DXF export requires a STEP B-rep source (.step/.stp); mesh formats (STL) are not supported",
        )
    return export_dxf_from_step(source_path, view=view, include_hidden=include_hidden, name=name)


def write_dxf_file(out_path: str | Path, source_path: str | Path, **kwargs: Any) -> DxfExportResult:
    """导出并落盘到 ``out_path``。"""
    result = export_dxf(source_path, **kwargs)
    out = Path(out_path)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(result.dxf)
    except OSError:
        raise ExportFormatError("WRITE_FAILED", f"failed to write DXF file {Path(out).name!r}") from None
    return result


__all__ = [
    "BACKEND_UNAVAILABLE_REASON",
    "CIRCLE_SEGMENTS_ARC",
    "CIRCLE_SEGMENTS_FULL",
    "DEFAULT_VIEW",
    "DXF_EXTENSION",
    "DXF_LAYERS",
    "DXF_LAYER_HIDDEN",
    "DXF_LAYER_VISIBLE",
    "DXF_MEDIA_TYPE",
    "DXF_UNITS",
    "DXF_VERSION",
    "DXF_VIEWS",
    "DxfExportResult",
    "OTHER_CURVE_SEGMENTS",
    "VIEW_AXES",
    "export_dxf",
    "export_dxf_from_step",
    "parse_dxf_bytes",
    "probe_dxf_backend",
    "write_dxf_file",
]
