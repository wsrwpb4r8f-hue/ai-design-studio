"""C2 文件格式补齐：OBJ / 3MF / IGES / DXF 真导出 + 独立回读 + API 单测。

覆盖：
  * **OBJ**（Wavefront ``.obj``）：独立文本解析器（不调用导出模块实现）校验 ``v``/``vn``/``f``
    计数、逐面平板法线单位长度且与三角面几何一致、索引不越界、按索引闭合可定向
    （每条无向边恰被两个相反方向的三角面共享）、有向体积、包围盒误差；单文件 vs
    ``include_mtl=True`` 轻量 ``.mtl`` 侧车；坏输入（缺文件/空文件/损坏 STEP/垃圾 STL/
    越界索引/NaN/全退化面/不支持后缀/未知材质/STL 给容差）全部结构化拒绝且不泄路径；
  * **3MF**（``.3mf``）：独立 ``zipfile`` + ``ElementTree`` 解析 OPC 包（``[Content_Types].xml`` /
    ``_rels/.rels`` / ``3D/3dmodel.model``）、Core 命名空间、``unit="millimeter"``、顶点/三角形
    计数、索引范围、无退化面、有向体积、包围盒误差、固定 zip 时间戳与字节确定性；可选
    ``trimesh`` 交叉回读（环境缺 lxml 时诚实 skip）；坏输入结构化拒绝；
  * **IGES**（``.igs``/``.iges``）：独立 80 列五段解析（``S``/``G``/``D``/``P``/``T``，T 段声明
    行数 == 实际、D 段成对、含 186 MSBO 实体与 144 修剪曲面、单位 MM、日期字段规范化为
    20270101.000000）；独立 OCCT ``IGESControl_Reader`` 回读 → ``build123d.Compound`` 校验
    包围盒误差与体积误差、实体数/面数/is_valid；后端不可用时诚实 fail-closed（503 /
    ``EXPORT_BACKEND_UNAVAILABLE``，绝不写假文件）；STL 源明确拒绝；
  * **DXF**（``.dxf``）：独立组码解析器校验 ASCII DXF R12（AC1009）``HEADER``/``TABLES``/
    ``BLOCKS``/``ENTITIES``/``EOF``、``LINE`` 实体计数/图层/坐标、包围盒误差、字节确定性；
    OCCT HLR 投影视角（top/front/right/iso）与隐藏线；``ezdxf`` 交叉核对（读取版本、
    实体数、audit 0 errors，环境无 ezdxf 时 skip）；坏输入（STL 源/非法 view/损坏 STEP）拒绝；
  * **API**：``GET /api/v2/export/formats``（8 格式真实状态；``dwg`` 恒 unavailable +
    ``reasons=["dwg_proprietary_format_no_open_writer"]``，绝不以 DXF 冒充 DWG）；
    ``POST /api/v2/export/{obj,3mf,iges,dxf}`` 字节流 + ``X-AIS-Export-*`` 头 + ``?meta=1``；
    ``POST /api/v2/export/dwg`` 501 诚实拒收；路径穿越 / 符号链接逃逸 / 白名单外 403 /
    控制字符 400；已建 ``project_id+version`` 与受控夹具 ``fixture=P01``；既有 GLB 端点无回归。
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import struct
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

import build123d as bd
import numpy as np
import pytest
from conftest import load_script, load_spec
from fastapi.testclient import TestClient

from ais.config import load_settings
from ais.export.dxf import (
    CIRCLE_SEGMENTS_ARC,
    CIRCLE_SEGMENTS_FULL,
    DXF_LAYERS,
    DXF_VERSION,
    OTHER_CURVE_SEGMENTS,
    export_dxf,
    export_dxf_from_step,
    parse_dxf_bytes,
    probe_dxf_backend,
    write_dxf_file,
)
from ais.export.formats import (
    C2_EXPORT_FORMATS,
    DWG_UNAVAILABLE_REASONS,
    EXPORT_FORMAT_ORDER,
    probe_export_formats,
)
from ais.export.geometry_io import ExportFormatError
from ais.export.iges import (
    IGES_REFERENCE_DATE,
    export_iges,
    inspect_iges_text,
    probe_iges_backend,
    read_iges_metrics,
)
from ais.export.obj import (
    OBJ_MEDIA_TYPE,
    export_obj,
    export_obj_from_mesh,
    export_obj_from_step,
    export_obj_from_stl,
    write_obj_file,
)
from ais.export.threemf import (
    THREEMF_CONTENT_TYPES_NS,
    THREEMF_CORE_NS,
    THREEMF_FIXED_ZIP_DATE,
    THREEMF_MEDIA_TYPE,
    THREEMF_MODEL_REL_TYPE,
    THREEMF_RELS_NS,
    export_3mf,
    export_3mf_from_mesh,
    export_3mf_from_step,
    export_3mf_from_stl,
    write_3mf_file,
)
from ais.server import create_app

ANALYTIC_BBOX_MM = {"P01": [100.0, 60.0, 8.0], "P02": [80.0, 50.0, 60.0], "P03": [120.0, 120.0, 12.0]}
PART_NAMES = ("P01", "P02", "P03")

# 40×30×10 mm 立方体网格（12 三角形，顶点按右手外向绕序）
CUBE_V = np.array(
    [
        [0.0, 0.0, 0.0],
        [40.0, 0.0, 0.0],
        [40.0, 30.0, 0.0],
        [0.0, 30.0, 0.0],
        [0.0, 0.0, 10.0],
        [40.0, 0.0, 10.0],
        [40.0, 30.0, 10.0],
        [0.0, 30.0, 10.0],
    ]
)
CUBE_F = np.array(
    [
        [0, 2, 1],
        [0, 3, 2],
        [4, 5, 6],
        [4, 6, 7],
        [0, 1, 5],
        [0, 5, 4],
        [1, 2, 6],
        [1, 6, 5],
        [2, 3, 7],
        [2, 7, 6],
        [3, 0, 4],
        [3, 4, 7],
    ]
)


# =========================================================================== #
# 独立解析器（仅 stdlib/numpy/build123d，不调用导出模块的解析代码）
# =========================================================================== #
def _signed_volume(v: np.ndarray, f: np.ndarray) -> float:
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    return float(np.einsum("ij,ij->i", a, np.cross(b, c)).sum() / 6.0)


def _edge_manifold_stats(f: np.ndarray) -> tuple[int, int]:
    """返回 (total_edges, bad_edges)：每条无向边必须恰出现 2 次且方向相反。"""
    edges: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for a, b, c in f:
        for i, j in ((int(a), int(b)), (int(b), int(c)), (int(c), int(a))):
            key = (i, j) if i < j else (j, i)
            edges.setdefault(key, []).append((i, j))
    bad = 0
    for e in edges.values():
        if len(e) != 2 or e[0] == e[1]:
            bad += 1
    return len(edges), bad


def parse_obj_text(raw: bytes) -> dict:
    """独立 Wavefront OBJ 文本解析器。"""
    text = raw.decode("utf-8")
    assert "\r" not in text
    comments: list[str] = []
    verts: list[list[float]] = []
    normals: list[list[float]] = []
    faces: list[list[int]] = []
    face_normals: list[list[int]] = []
    mtllib = None
    usemtl = None
    smooth = None
    objects: list[str] = []
    data_lines = 0
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            comments.append(s[1:].strip())
            continue
        data_lines += 1
        parts = s.split()
        tag = parts[0]
        if tag == "v":
            assert len(parts) == 4, s
            verts.append([float(x) for x in parts[1:4]])
        elif tag == "vn":
            assert len(parts) == 4, s
            normals.append([float(x) for x in parts[1:4]])
        elif tag == "f":
            assert len(parts) == 4, "triangles only"
            vi: list[int] = []
            ni: list[int] = []
            for tok in parts[1:]:
                assert tok.count("//") == 1, tok
                a, b = tok.split("//")
                vi.append(int(a) - 1)
                ni.append(int(b) - 1)
            faces.append(vi)
            face_normals.append(ni)
        elif tag == "mtllib":
            mtllib = parts[1]
        elif tag == "usemtl":
            usemtl = parts[1]
        elif tag == "s":
            smooth = parts[1]
        elif tag == "o":
            objects.append(" ".join(parts[1:]))
        else:
            raise AssertionError(f"unexpected OBJ statement {tag!r}")
    v = np.array(verts, dtype=np.float64)
    n = np.array(normals, dtype=np.float64)
    f = np.array(faces, dtype=np.int64)
    fn = np.array(face_normals, dtype=np.int64)
    assert v.ndim == 2 and v.shape[1] == 3 and f.ndim == 2 and f.shape[1] == 3
    assert (f >= 0).all() and (f < len(v)).all()
    assert (fn >= 0).all() and (fn < len(n)).all()
    # 每个面 3 个顶点共享同一法线索引
    assert (fn[:, 0] == fn[:, 1]).all() and (fn[:, 1] == fn[:, 2]).all()
    return {
        "comments": comments,
        "vertices": v,
        "normals": n,
        "faces": f,
        "face_normal_index": fn[:, 0],
        "mtllib": mtllib,
        "usemtl": usemtl,
        "smooth": smooth,
        "objects": objects,
        "data_lines": data_lines,
        "text": text,
    }


def validate_obj_mesh(parsed: dict) -> dict:
    """结构 + 几何一致性校验：法线单位且与面几何一致、闭合流形、有向体积。"""
    v, n, f = parsed["vertices"], parsed["normals"], parsed["faces"]
    assert len(f) > 0 and len(v) > 0
    lens = np.linalg.norm(n, axis=1)
    assert np.allclose(lens, 1.0, atol=1e-4), lens.min()
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    cross = np.cross(b - a, c - a)
    area = np.linalg.norm(cross, axis=1)
    assert (area > 1e-12).all(), "no degenerate triangles allowed in output"
    geo_n = cross / area[:, None]
    ref_n = n[parsed["face_normal_index"]]
    dots = np.einsum("ij,ij->i", geo_n, ref_n)
    assert (dots > 0.9999).all(), dots.min()
    total_edges, bad_edges = _edge_manifold_stats(f)
    bbox = {
        "min": [float(x) for x in v.min(axis=0)],
        "max": [float(x) for x in v.max(axis=0)],
        "size": [float(x) for x in (v.max(axis=0) - v.min(axis=0))],
    }
    return {
        "triangles": int(len(f)),
        "vertices": int(len(v)),
        "normals": int(len(n)),
        "total_edges": total_edges,
        "bad_edges": bad_edges,
        "volume_mm3": _signed_volume(v, f),
        "bbox": bbox,
    }


def parse_3mf_independent(raw: bytes) -> dict:
    """独立 3MF OPC 包解析：zipfile + ElementTree，不依赖导出模块内部逻辑。"""
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        assert zf.testzip() is None, "zip CRC error"
        infos = zf.infolist()
        names = zf.namelist()
        blobs = {name: zf.read(name) for name in names}
    assert set(names) == {"[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model"}, names
    assert names[0] == "[Content_Types].xml"
    for info in infos:
        assert info.date_time == THREEMF_FIXED_ZIP_DATE
        assert info.compress_type == zipfile.ZIP_DEFLATED

    ct_root = ET.fromstring(blobs["[Content_Types].xml"])
    assert ct_root.tag == f"{{{THREEMF_CONTENT_TYPES_NS}}}Types"
    defaults = {
        el.get("Extension"): el.get("ContentType")
        for el in ct_root.findall(f"{{{THREEMF_CONTENT_TYPES_NS}}}Default")
    }
    assert defaults["rels"] == "application/vnd.openxmlformats-package.relationships+xml"
    assert defaults["model"] == "application/vnd.ms-package.3dmanufacturing-3dmodel+xml"

    rels_root = ET.fromstring(blobs["_rels/.rels"])
    assert rels_root.tag == f"{{{THREEMF_RELS_NS}}}Relationships"
    rels = rels_root.findall(f"{{{THREEMF_RELS_NS}}}Relationship")
    assert len(rels) == 1
    assert rels[0].get("Target") == "/3D/3dmodel.model"
    assert rels[0].get("Type") == THREEMF_MODEL_REL_TYPE
    assert rels[0].get("Id")

    model = ET.fromstring(blobs["3D/3dmodel.model"])
    ns = f"{{{THREEMF_CORE_NS}}}"
    assert model.tag == ns + "model"
    assert model.get("unit") == "millimeter"
    metadata = {el.get("name"): el.text for el in model.findall(ns + "metadata")}
    resources = model.find(ns + "resources")
    assert resources is not None
    objects = resources.findall(ns + "object")
    assert len(objects) == 1
    obj = objects[0]
    assert obj.get("id") == "1" and obj.get("type") == "model"
    mesh = obj.find(ns + "mesh")
    assert mesh is not None
    v_els = mesh.find(ns + "vertices").findall(ns + "vertex")
    t_els = mesh.find(ns + "triangles").findall(ns + "triangle")
    v = np.array([[float(el.get("x")), float(el.get("y")), float(el.get("z"))] for el in v_els], dtype=np.float64)
    f = np.array([[int(el.get("v1")), int(el.get("v2")), int(el.get("v3"))] for el in t_els], dtype=np.int64)
    assert len(v) > 0 and len(f) > 0
    assert np.isfinite(v).all()
    assert (f >= 0).all() and (f < len(v)).all()
    assert ((f[:, 0] != f[:, 1]) & (f[:, 1] != f[:, 2]) & (f[:, 0] != f[:, 2])).all()
    build = model.find(ns + "build")
    items = build.findall(ns + "item")
    assert len(items) == 1 and items[0].get("objectid") == "1"
    total_edges, bad_edges = _edge_manifold_stats(f)
    return {
        "vertices": v,
        "faces": f,
        "metadata": metadata,
        "object_name": obj.get("name"),
        "triangles": int(len(f)),
        "vertex_count": int(len(v)),
        "bad_edges": bad_edges,
        "total_edges": total_edges,
        "volume_mm3": _signed_volume(v, f),
        "bbox": {
            "min": [float(x) for x in v.min(axis=0)],
            "max": [float(x) for x in v.max(axis=0)],
            "size": [float(x) for x in (v.max(axis=0) - v.min(axis=0))],
        },
        "model_xml": blobs["3D/3dmodel.model"].decode("utf-8"),
    }


def parse_iges_independent(raw: bytes) -> dict:
    """独立 IGES 80 列定长记录解析器（S/G/D/P/T 五段 + T 段对账 + 实体类型）。"""
    text = raw.decode("ascii")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    assert all(len(line) == 80 for line in lines), "IGES records must be 80 columns"
    sections = {"S": 0, "G": 0, "D": 0, "P": 0, "T": 0}
    d_lines: list[str] = []
    g_lines: list[str] = []
    t_line = None
    for line in lines:
        letter = line[72]
        assert letter in sections, letter
        sections[letter] += 1
        if letter == "D":
            d_lines.append(line)
        elif letter == "G":
            g_lines.append(line)
        elif letter == "T":
            assert t_line is None and sections["T"] == 1
            t_line = line
    assert t_line is not None
    m = re.match(r"^S\s*(\d+)G\s*(\d+)D\s*(\d+)P\s*(\d+)", t_line)
    assert m is not None, t_line
    declared = {"S": int(m.group(1)), "G": int(m.group(2)), "D": int(m.group(3)), "P": int(m.group(4))}
    for k in ("S", "G", "D", "P"):
        assert declared[k] == sections[k], (k, declared, sections)
    assert sections["S"] >= 1 and sections["G"] >= 1 and sections["D"] >= 2 and sections["P"] >= 1
    assert len(d_lines) % 2 == 0
    assert t_line.endswith("T0000001"), "expected single terminator record"
    entity_types: dict[str, int] = {}
    for i in range(0, len(d_lines), 2):
        code = str(int(d_lines[i][0:8]))
        entity_types[code] = entity_types.get(code, 0) + 1
    # 每个 D 条目成对：第二行 sequence 应为奇数/偶数连续（1,2,3,4...）
    seqs = [int(d_lines[i][73:80]) for i in range(len(d_lines))]
    assert seqs == list(range(1, len(d_lines) + 1))
    g_text = "".join(g_lines)
    assert "2HMM" in g_text, "global section must declare MM units"
    assert ",2,2HMM," in g_text, "global section unit flag must be 2 (mm)"
    # 日期时间字段全部规范化为固定参考值
    stamps = re.findall(r"\d{8}\.\d{6}", text)
    assert stamps and all(s == IGES_REFERENCE_DATE for s in stamps), stamps
    assert f"15H{IGES_REFERENCE_DATE}" in text
    return {
        "lines": len(lines),
        "sections": sections,
        "declared": declared,
        "entity_types": entity_types,
        "g_text": g_text,
        "text": text,
    }


def parse_dxf_independent(raw: bytes) -> dict:
    """独立 ASCII DXF 组码解析器（与 ais.export.dxf.parse_dxf_bytes 分别实现）。"""
    text = raw.decode("ascii")
    assert text.endswith("\n")
    lines = text.split("\n")[:-1]
    assert len(lines) % 2 == 0
    pairs: list[tuple[int, str]] = []
    for i in range(0, len(lines), 2):
        code = int(lines[i].strip())
        pairs.append((code, lines[i + 1]))
    assert pairs[-1] == (0, "EOF")
    assert pairs[0] == (0, "SECTION") and pairs[1] == (2, "HEADER")

    sections: list[str] = []
    header: dict[str, list[str]] = {}
    current_var: str | None = None
    tables: list[str] = []
    layer_names: list[str] = []
    ltypes: list[str] = []
    entities: dict[str, int] = {}
    lines_out: list[dict] = []
    in_layer_table = False
    in_ltype_table = False
    in_entities = False
    i = 0
    n = len(pairs)
    while i < n:
        code, val = pairs[i]
        if code == 0 and val == "SECTION":
            assert pairs[i + 1][0] == 2
            sections.append(pairs[i + 1][1])
            in_entities = pairs[i + 1][1] == "ENTITIES"
            i += 2
            continue
        if code == 9 and val.startswith("$"):
            current_var = val
            header.setdefault(current_var, [])
            i += 1
            continue
        if current_var is not None and sections and sections[-1] == "HEADER" and code != 0:
            header[current_var].append(val)
            i += 1
            continue
        if code == 0 and val == "ENDSEC":
            current_var = None
            in_layer_table = False
            in_ltype_table = False
            in_entities = False
            i += 1
            continue
        # TABLES
        if code == 0 and val == "TABLE" and pairs[i + 1] == (2, "LTYPE"):
            tables.append("LTYPE")
            in_ltype_table = True
            i += 2
            continue
        if code == 0 and val == "TABLE" and pairs[i + 1] == (2, "LAYER"):
            tables.append("LAYER")
            in_layer_table = True
            i += 2
            continue
        if code == 0 and val == "ENDTAB":
            in_layer_table = in_ltype_table = False
            i += 1
            continue
        if in_ltype_table and code == 0 and val == "LTYPE":
            # 下一条 (2, name) 是线型名
            j = i + 1
            while j < n and pairs[j][0] != 2:
                j += 1
            ltypes.append(pairs[j][1])
            i = j + 1
            continue
        if in_layer_table and code == 0 and val == "LAYER":
            j = i + 1
            while j < n and pairs[j][0] != 2:
                j += 1
            layer_names.append(pairs[j][1])
            i = j + 1
            continue
        # ENTITIES
        if in_entities and code == 0 and val != "ENDSEC":
            etype = val
            entities[etype] = entities.get(etype, 0) + 1
            assert etype == "LINE", f"only LINE entities expected, got {etype}"
            rec: dict[str, float | str | None] = {
                "layer": None,
                "x1": None,
                "y1": None,
                "z1": None,
                "x2": None,
                "y2": None,
                "z2": None,
            }
            j = i + 1
            while j < n and pairs[j][0] != 0:
                c, v = pairs[j]
                if c == 8:
                    rec["layer"] = v
                elif c == 10:
                    rec["x1"] = float(v)
                elif c == 20:
                    rec["y1"] = float(v)
                elif c == 30:
                    rec["z1"] = float(v)
                elif c == 11:
                    rec["x2"] = float(v)
                elif c == 21:
                    rec["y2"] = float(v)
                elif c == 31:
                    rec["z2"] = float(v)
                else:
                    raise AssertionError(f"unexpected LINE group code {c}")
                j += 1
            lines_out.append(rec)  # type: ignore[arg-type]
            i = j
            continue
        i += 1

    assert sections == ["HEADER", "TABLES", "BLOCKS", "ENTITIES"], sections
    assert header["$ACADVER"] == [DXF_VERSION]
    assert header["$EXTMIN"][:2] == header["$LIMMIN"][:2]
    assert header["$EXTMAX"][:2] == header["$LIMMAX"][:2]
    assert tables == ["LTYPE", "LAYER"]
    assert ltypes == ["CONTINUOUS"]
    assert layer_names == list(DXF_LAYERS)

    xs: list[float] = []
    ys: list[float] = []
    used_layers: dict[str, int] = {}
    for rec in lines_out:
        assert rec["layer"] in ("VISIBLE", "HIDDEN"), rec["layer"]
        assert rec["z1"] == 0.0 and rec["z2"] == 0.0
        for k in ("x1", "y1", "x2", "y2"):
            assert rec[k] is not None and math.isfinite(float(rec[k])), rec
        xs.extend([float(rec["x1"]), float(rec["x2"])])
        ys.extend([float(rec["y1"]), float(rec["y2"])])
        used_layers[str(rec["layer"])] = used_layers.get(str(rec["layer"]), 0) + 1
    bbox = {
        "min": [min(xs), min(ys)],
        "max": [max(xs), max(ys)],
        "size": [max(xs) - min(xs), max(ys) - min(ys)],
    }
    return {
        "pairs_count": len(pairs),
        "sections": sections,
        "header": header,
        "entities": entities,
        "line_count": len(lines_out),
        "lines": lines_out,
        "used_layers": used_layers,
        "bbox": bbox,
        "text": text,
    }


def _occt_read_iges_direct(iges_bytes: bytes, tmp_path: Path, name: str = "readback.igs") -> dict:
    """独立回读 IGES：直接调用 OCCT IGESControl_Reader + build123d.Compound（不经导出模块）。"""
    from nanocct.IFSelect import IFSelect_ReturnStatus
    from nanocct.IGESControl import IGESControl_Reader

    p = tmp_path / name
    p.write_bytes(iges_bytes)
    reader = IGESControl_Reader()
    status = reader.ReadFile(str(p))
    assert status == IFSelect_ReturnStatus.IFSelect_RetDone
    assert reader.NbRootsForTransfer() >= 1
    assert reader.TransferRoots() >= 1
    assert reader.NbShapes() >= 1
    sh = reader.OneShape()
    assert sh is not None
    compound = bd.Compound(sh)
    solids = list(compound.solids())
    faces = list(compound.faces())
    bb = compound.bounding_box()
    vol = float(sum(float(s.volume) for s in solids)) if solids else float(compound.volume)
    return {
        "solids": len(solids),
        "faces": len(faces),
        "volume_mm3": vol,
        "is_valid": bool(compound.is_valid),
        "bbox": {
            "min": [float(bb.min.X), float(bb.min.Y), float(bb.min.Z)],
            "max": [float(bb.max.X), float(bb.max.Y), float(bb.max.Z)],
            "size": [float(bb.size.X), float(bb.size.Y), float(bb.size.Z)],
        },
    }


# =========================================================================== #
# 固件
# =========================================================================== #
@pytest.fixture(scope="module")
def plate_files(tmp_path_factory):
    """真实 40×30×10 mm 平板 STEP / STL（体积 12000 mm³，12 三角面）。"""
    d = tmp_path_factory.mktemp("c2-plate")
    step = d / "plate_40x30x10.step"
    stl = d / "plate_40x30x10.stl"
    assert bd.export_step(bd.Box(40, 30, 10), str(step))
    assert bd.export_stl(bd.Box(40, 30, 10), str(stl))
    return {"dir": d, "step": str(step), "stl": str(stl)}


def _make_app(tmp_path, roots=None):
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    app = create_app(settings=settings, enable_live_vlm=False)
    if roots is not None:
        app.state.export_allowed_roots = list(roots)
    return app, TestClient(app)


@pytest.fixture()
def api_env(tmp_path, plate_files):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    step = allowed / "plate_40x30x10.step"
    stl = allowed / "plate_40x30x10.stl"
    step.write_bytes(Path(plate_files["step"]).read_bytes())
    stl.write_bytes(Path(plate_files["stl"]).read_bytes())
    app, tc = _make_app(tmp_path, roots=[allowed])
    return {"app": app, "tc": tc, "allowed": allowed, "step": step, "stl": stl, "tmp": tmp_path}


# =========================================================================== #
# 1) 格式注册表 / 可用性探测 / dwg 诚实不可用
# =========================================================================== #
def test_probe_export_formats_contract_and_dwg_unavailable():
    doc = probe_export_formats()
    assert doc["ok"] is True and doc["module"] == "export_formats"
    assert doc["count"] == 8 == len(EXPORT_FORMAT_ORDER)
    assert [f["format"] for f in doc["formats"]] == list(EXPORT_FORMAT_ORDER)
    assert doc["available_count"] + doc["unavailable_count"] == 8
    by_fmt = doc["format_index"]
    assert set(by_fmt) == set(EXPORT_FORMAT_ORDER)
    for fmt, entry in by_fmt.items():
        assert entry["status"] == ("available" if entry["available"] else "unavailable")
        if entry["available"]:
            assert entry["reasons"] == []
        else:
            assert entry["reasons"], f"{fmt} unavailable must carry machine-readable reasons"

    # 本环境 4 个 C2 格式都可真导出
    for fmt in C2_EXPORT_FORMATS:
        assert by_fmt[fmt]["available"] is True, (fmt, by_fmt[fmt])
        assert by_fmt[fmt]["endpoint"] == f"POST /api/v2/export/{fmt}"

    # MIME / 扩展名
    assert by_fmt["obj"]["media_type"] == "model/obj" and by_fmt["obj"]["extensions"] == [".obj"]
    assert by_fmt["3mf"]["media_type"] == "model/3mf" and by_fmt["3mf"]["extensions"] == [".3mf"]
    assert by_fmt["iges"]["media_type"] == "model/iges" and by_fmt["iges"]["extensions"] == [".igs", ".iges"]
    assert by_fmt["dxf"]["media_type"] == "image/vnd.dxf" and by_fmt["dxf"]["extensions"] == [".dxf"]
    assert by_fmt["glb"]["media_type"] == "model/gltf-binary"
    assert by_fmt["glb"]["endpoint"] == "POST /api/v2/export/glb"
    assert by_fmt["step"]["available"] is True and by_fmt["stl"]["available"] is True

    # dwg 恒为 unavailable，且绝不以 DXF 冒充
    dwg = by_fmt["dwg"]
    assert dwg["available"] is False and dwg["status"] == "unavailable"
    assert dwg["reasons"] == list(DWG_UNAVAILABLE_REASONS) == ["dwg_proprietary_format_no_open_writer"]
    assert dwg["endpoint"] is None and dwg["extensions"] == [".dwg"]
    dwg_entry = next(f for f in doc["formats"] if f["format"] == "dwg")
    limits_text = " ".join(dwg_entry["limits"])
    assert "绝不以 DXF 冒充 DWG" in limits_text
    assert "501" in limits_text

    # 每个可用格式都给出诚实边界 limits
    for f in doc["formats"]:
        if f["available"]:
            assert f["limits"], f["format"]
            assert f["note"]


def test_probe_export_formats_honest_when_backends_missing(monkeypatch):
    """后端探测返回不可用时，注册表如实标记 unavailable 并保留 reasons。"""
    import ais.export.formats as fm

    monkeypatch.setattr(
        fm,
        "probe_iges_backend",
        lambda: {"available": False, "backend": None, "reasons": ["occt_iges_backend_unavailable"], "write_mode": None, "units": None},
    )
    monkeypatch.setattr(
        fm,
        "probe_dxf_backend",
        lambda: {"available": False, "backend": None, "reasons": ["build123d_unavailable"], "projection": None},
    )
    doc = probe_export_formats()
    idx = doc["format_index"]
    assert idx["iges"]["available"] is False and idx["iges"]["status"] == "unavailable"
    assert idx["iges"]["reasons"] == ["occt_iges_backend_unavailable"]
    assert idx["dxf"]["available"] is False and idx["dxf"]["status"] == "unavailable"
    assert idx["dxf"]["reasons"] == ["build123d_unavailable"]
    assert idx["dwg"]["available"] is False
    # obj/3mf 仍可用（不依赖 OCCT IGES / HLR）
    assert idx["obj"]["available"] is True and idx["3mf"]["available"] is True


# =========================================================================== #
# 2) OBJ：内存网格（立方体）+ 独立解析 + MTL + 负例
# =========================================================================== #
def test_obj_from_mesh_cube_roundtrip_normals_closed_and_mtl():
    res = export_obj_from_mesh(CUBE_V, CUBE_F, name="cube_40x30x10", material="aluminum_6061")
    assert res.mtl is None
    parsed = parse_obj_text(res.obj)
    geo = validate_obj_mesh(parsed)
    assert geo["bad_edges"] == 0, "cube mesh must be closed & consistently oriented"
    assert geo["triangles"] == 12 and geo["vertices"] == 8 and geo["normals"] == 6
    assert geo["bbox"]["size"] == pytest.approx([40.0, 30.0, 10.0], abs=1e-9)
    assert geo["volume_mm3"] == pytest.approx(12000.0, rel=1e-9)
    assert parsed["smooth"] == "off"
    assert parsed["objects"] == ["cube_40x30x10"]
    assert parsed["mtllib"] is None and parsed["usemtl"] is None
    comments = "\n".join(parsed["comments"])
    assert "units: mm" in comments and "up_axis: Z" in comments
    assert "material_preset: aluminum_6061" in comments
    assert "vertices: 8, faces: 12, normals: 6" in comments
    # 元数据与解析一致
    md = res.metadata
    assert md["ok"] is True and md["module"] == "obj_export"
    assert md["obj"]["bytes"] == len(res.obj) == res.byte_length
    assert md["obj"]["sha256"] == hashlib.sha256(res.obj).hexdigest()
    assert md["obj"]["single_file"] is True and md["obj"]["mtl_sidecar"] is False
    assert md["mesh"]["vertices"] == 8 and md["mesh"]["faces"] == 12 and md["mesh"]["normals"] == 6
    assert md["mesh"]["source_vertices"] == 8
    assert md["bbox_source_mm"]["size"] == pytest.approx([40.0, 30.0, 10.0], abs=1e-9)
    assert md["material"]["preset"] == "aluminum_6061" and md["material"]["embedded"] is False

    # include_mtl=True → 轻量 .mtl 侧车 + mtllib/usemtl 行
    res_mtl = export_obj_from_mesh(CUBE_V, CUBE_F, name="cube", material="steel_304", include_mtl=True)
    assert res_mtl.mtl is not None
    parsed_mtl = parse_obj_text(res_mtl.obj)
    assert parsed_mtl["mtllib"] == "cube.mtl" and parsed_mtl["usemtl"] == "steel_304"
    validate_obj_mesh(parsed_mtl)
    mtl_text = res_mtl.mtl.decode("ascii")
    assert "newmtl steel_304" in mtl_text and "Kd " in mtl_text and "illum 2" in mtl_text
    assert res_mtl.metadata["obj"]["mtl_sidecar"] is True
    assert res_mtl.metadata["obj"]["mtl_sha256"] == hashlib.sha256(res_mtl.mtl).hexdigest()
    assert res_mtl.metadata["material"]["embedded"] is True
    # 确定性
    again = export_obj_from_mesh(CUBE_V, CUBE_F, name="cube_40x30x10", material="aluminum_6061")
    assert again.obj == res.obj
    # 未知材质结构化拒绝
    with pytest.raises(ExportFormatError) as ei:
        export_obj_from_mesh(CUBE_V, CUBE_F, material="unobtainium")
    assert ei.value.code == "UNKNOWN_MATERIAL"
    assert ei.value.details.get("available")


def test_obj_bad_mesh_and_file_inputs_rejected_structurally(tmp_path):
    d = tmp_path / "neg"
    d.mkdir()
    (d / "empty.step").write_text("", encoding="utf-8")
    (d / "empty.stl").write_bytes(b"")
    (d / "garbage.stl").write_bytes(b"this is not an stl\n" * 4)
    (d / "corrupt.step").write_text("this is not a STEP file\n", encoding="utf-8")
    (d / "model.obj").write_text("v 0 0 0\n", encoding="utf-8")
    missing = d / "missing.step"
    (d / "dir.step").mkdir()

    cases = [
        (missing, "FILE_NOT_FOUND"),
        (d / "dir.step", "FILE_NOT_FOUND"),
        (d / "empty.stl", "EMPTY_FILE"),
        (d / "empty.step", "EMPTY_FILE"),
        (d / "corrupt.step", "GEOMETRY_LOAD_FAILED"),
        (d / "garbage.stl", "EMPTY_MESH"),
        (d / "model.obj", "UNSUPPORTED_FORMAT"),
    ]
    for path, expected in cases:
        with pytest.raises(ExportFormatError) as ei:
            export_obj(path)
        err = ei.value
        assert err.code == expected, (path.name, err.code)
        assert err.message
        assert str(d) not in err.message and str(tmp_path) not in err.message
        assert err.to_dict()["code"] == expected

    with pytest.raises(ExportFormatError) as ei:
        export_obj_from_step(d / "model.obj")
    assert ei.value.code == "UNSUPPORTED_FORMAT"
    with pytest.raises(ExportFormatError) as ei:
        export_obj_from_stl(missing)
    assert ei.value.code == "FILE_NOT_FOUND"

    bad_meshes = [
        ([[0, 0, 0], [1, 0, 0], [0, 1, 0]], [[0, 1, 5]], "INVALID_MESH"),  # 越界索引
        ([[0, 0, 0], [1, 0, 0], [0, 1, 0]], [[0, -1, 2]], "INVALID_MESH"),
        ([[0, 0, 0], [1, 0, 0], [0, float("nan"), 0]], [[0, 1, 2]], "INVALID_MESH"),
        ([[0, 0, 0], [1, 0, 0], [0, 0, 0]], [[0, 1, 2]], "EMPTY_MESH"),  # 全退化
        ([[0, 0, 0], [1, 0, 0], [2, 0, 0]], [[0, 1, 2]], "EMPTY_MESH"),  # 共线
        ([[0, 0, 0], [1, 0, 0], [0, 1, 0]], [], "EMPTY_MESH"),
        ([[0, 0, 0], [1, 0, 0], [0, 1, 0]], [[0, 1]], "INVALID_MESH"),
    ]
    for verts, faces, expected in bad_meshes:
        with pytest.raises(ExportFormatError) as ei:
            export_obj_from_mesh(verts, faces)
        assert ei.value.code == expected

    # 容差参数校验（STEP 范围 / STL 不接受）
    box_step = d / "box.step"
    box_stl = d / "box.stl"
    assert bd.export_step(bd.Box(10, 10, 10), str(box_step))
    assert bd.export_stl(bd.Box(10, 10, 10), str(box_stl))
    for kw in ({"linear_tolerance_mm": 0.0}, {"linear_tolerance_mm": -1}, {"linear_tolerance_mm": 99}, {"angular_tolerance_rad": 0}, {"angular_tolerance_rad": 3.0}):
        with pytest.raises(ExportFormatError) as ei:
            export_obj_from_step(box_step, **kw)
        assert ei.value.code == "INVALID_PARAMETER"
    with pytest.raises(ExportFormatError) as ei2:
        export_obj(box_stl, linear_tolerance_mm=0.01)
    assert ei2.value.code == "INVALID_PARAMETER"

    # 写文件（含 MTL 侧车）
    out = tmp_path / "out" / "cube.obj"
    written = write_obj_file(out, box_step, include_mtl=True)
    assert out.is_file() and out.read_bytes() == written.obj
    assert (tmp_path / "out" / "cube.mtl").read_bytes() == written.mtl
    parsed = parse_obj_text(out.read_bytes())
    assert parsed["mtllib"] == "cube.mtl"


# =========================================================================== #
# 3) OBJ：真实 P01/P02/P03（STEP 三角化 + STL 网格）误差门禁
# =========================================================================== #
def test_obj_p01_p02_p03_step_and_stl_real_geometry(part_runs):
    for name in PART_NAMES:
        run = part_runs[name]
        expected = np.array(ANALYTIC_BBOX_MM[name])
        vol_expected = float(run.measurement["volume"])

        res = export_obj_from_step(run.build["step_path"], name=name)
        parsed = parse_obj_text(res.obj)
        geo = validate_obj_mesh(parsed)
        assert geo["bad_edges"] == 0, f"{name} STEP OBJ must be a closed oriented manifold"
        assert geo["triangles"] > 100
        assert geo["triangles"] == res.metadata["mesh"]["faces"] == res.metadata["mesh"]["source_triangles"]
        assert geo["vertices"] == res.metadata["mesh"]["vertices"]
        assert res.metadata["mesh"]["degenerate_triangles_dropped"] == 0
        assert res.metadata["mesh"]["source_vertices"] > geo["vertices"], "OCCT per-face vertex copies welded"
        err = np.abs(np.array(geo["bbox"]["size"]) - expected)
        assert float(err.max()) <= 0.1, (name, geo["bbox"]["size"], err.tolist())
        assert res.metadata["bbox_source_mm"]["size"] == pytest.approx(geo["bbox"]["size"], abs=1e-6)
        assert geo["volume_mm3"] > 0
        assert geo["volume_mm3"] == pytest.approx(vol_expected, rel=0.02)
        assert str(getattr(run, "artifact_dir", "")) not in json.dumps(res.metadata, ensure_ascii=False)
        assert res.metadata["source"]["format"] == "step"
        assert res.metadata["source"]["basename"] == "part.step"
        assert res.metadata["source"]["sha256"] == hashlib.sha256(Path(run.build["step_path"]).read_bytes()).hexdigest()
        assert res.metadata["tessellation"]["linear_tolerance_mm"] == 0.05
        assert res.metadata["tessellation"]["angular_tolerance_rad"] == 0.15
        # 确定性
        assert export_obj_from_step(run.build["step_path"], name=name).obj == res.obj

        # STL 网格来源
        res_stl = export_obj_from_stl(run.build["stl_path"], name=name)
        parsed_s = parse_obj_text(res_stl.obj)
        geo_s = validate_obj_mesh(parsed_s)
        assert geo_s["bad_edges"] == 0, f"{name} STL OBJ must be closed"
        assert geo_s["triangles"] > 100
        assert res_stl.metadata["source"]["format"] == "stl"
        assert res_stl.metadata["tessellation"] is None
        # 沙箱 STL 角容差 0.2 rad → P03 内接包围盒误差 0.0746 mm ≤ 0.1 mm
        err_s = np.abs(np.array(geo_s["bbox"]["size"]) - expected)
        assert float(err_s.max()) <= 0.1, (name, geo_s["bbox"]["size"], err_s.tolist())
        assert geo_s["volume_mm3"] == pytest.approx(vol_expected, rel=0.02)
        # 与 STEP→OBJ 包围盒差 ≤ 0.1 mm
        assert np.abs(np.array(geo_s["bbox"]["size"]) - np.array(geo["bbox"]["size"])).max() <= 0.1
        assert export_obj_from_stl(run.build["stl_path"], name=name).obj == res_stl.obj


def test_obj_step_tolerance_is_honoured(part_runs):
    step = part_runs["P03"].build["step_path"]
    coarse = export_obj_from_step(step, linear_tolerance_mm=0.5, angular_tolerance_rad=0.8)
    fine = export_obj_from_step(step, linear_tolerance_mm=0.01, angular_tolerance_rad=0.08)
    gc = validate_obj_mesh(parse_obj_text(coarse.obj))
    gf = validate_obj_mesh(parse_obj_text(fine.obj))
    assert gf["triangles"] > gc["triangles"]
    assert coarse.metadata["tessellation"]["linear_tolerance_mm"] == 0.5
    assert fine.metadata["tessellation"]["angular_tolerance_rad"] == 0.08
    assert gc["bad_edges"] == 0 and gf["bad_edges"] == 0


# =========================================================================== #
# 4) 3MF：OPC 包结构 + 独立解析 + 确定性 + trimesh 交叉回读
# =========================================================================== #
def test_3mf_from_mesh_cube_package_structure():
    res = export_3mf_from_mesh(CUBE_V, CUBE_F, name="cube_40x30x10")
    assert res.threemf[:2] == b"PK", "3MF must be a zip (OPC) package"
    parsed = parse_3mf_independent(res.threemf)
    assert parsed["vertex_count"] == 8 and parsed["triangles"] == 12
    assert parsed["bad_edges"] == 0
    assert parsed["bbox"]["size"] == pytest.approx([40.0, 30.0, 10.0], abs=1e-9)
    assert parsed["volume_mm3"] == pytest.approx(12000.0, rel=1e-9)
    assert parsed["object_name"] == "cube_40x30x10"
    assert parsed["metadata"]["Title"] == "cube_40x30x10"
    assert "AI Design Studio" in parsed["metadata"]["Application"]
    assert "No materials" in parsed["metadata"]["Description"]
    # 严格 3MF Core 最小结构（无扩展属性/命名空间污染）
    assert "<materials" not in parsed["model_xml"] and "<texture" not in parsed["model_xml"]
    assert "<colorgroup" not in parsed["model_xml"] and "requiredextensions" not in parsed["model_xml"]
    assert THREEMF_CORE_NS in parsed["model_xml"]

    md = res.metadata
    assert md["ok"] is True and md["module"] == "threemf_export"
    assert md["threemf"]["bytes"] == len(res.threemf) == res.byte_length
    assert md["threemf"]["sha256"] == hashlib.sha256(res.threemf).hexdigest()
    assert md["threemf"]["entries"] == ["[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model"]
    assert md["threemf"]["media_type"] == THREEMF_MEDIA_TYPE == "model/3mf"
    assert md["threemf"]["fixed_zip_timestamp"] == "2027-01-01T00:00:00"
    assert md["mesh"]["vertices"] == 8 and md["mesh"]["triangles"] == 12
    assert md["units"]["model_unit"] == "millimeter"
    assert md["spec"]["extensions"] == []
    assert "未实现 Materials & Properties" in md["honesty"]
    # 确定性：两次导出字节完全相同（固定 zip 时间戳）
    assert export_3mf_from_mesh(CUBE_V, CUBE_F, name="cube_40x30x10").threemf == res.threemf
    assert res.metadata["threemf"]["entry_bytes"]["3D/3dmodel.model"] > 0


def test_3mf_bad_mesh_and_file_inputs_rejected(tmp_path):
    d = tmp_path / "neg3mf"
    d.mkdir()
    (d / "empty.stl").write_bytes(b"")
    (d / "garbage.stl").write_bytes(b"not a mesh\n" * 4)
    (d / "corrupt.step").write_text("not step\n", encoding="utf-8")
    (d / "model.obj").write_text("v 0 0 0\n", encoding="utf-8")
    missing = d / "missing.stl"

    for path, expected in (
        (missing, "FILE_NOT_FOUND"),
        (d / "empty.stl", "EMPTY_FILE"),
        (d / "garbage.stl", "EMPTY_MESH"),
        (d / "corrupt.step", "GEOMETRY_LOAD_FAILED"),
        (d / "model.obj", "UNSUPPORTED_FORMAT"),
    ):
        with pytest.raises(ExportFormatError) as ei:
            export_3mf(path)
        err = ei.value
        assert err.code == expected, (path.name, err.code)
        assert str(d) not in err.message and str(tmp_path) not in err.message

    with pytest.raises(ExportFormatError) as ei:
        export_3mf_from_mesh([[0, 0, 0], [1, 0, 0], [0, 1, 0]], [[0, 1, 9]])
    assert ei.value.code == "INVALID_MESH"
    with pytest.raises(ExportFormatError) as ei:
        export_3mf_from_mesh([[0, 0, 0], [1, 0, 0], [2, 0, 0]], [[0, 1, 2]])
    assert ei.value.code == "EMPTY_MESH"

    # 容差：STEP 越界 / STL 不接受
    box_step = d / "box.step"
    box_stl = d / "box.stl"
    assert bd.export_step(bd.Box(10, 10, 10), str(box_step))
    assert bd.export_stl(bd.Box(10, 10, 10), str(box_stl))
    with pytest.raises(ExportFormatError) as ei:
        export_3mf_from_step(box_step, linear_tolerance_mm=99)
    assert ei.value.code == "INVALID_PARAMETER"
    with pytest.raises(ExportFormatError) as ei:
        export_3mf(box_stl, angular_tolerance_rad=0.05)
    assert ei.value.code == "INVALID_PARAMETER"

    out = tmp_path / "out" / "box.3mf"
    written = write_3mf_file(out, box_step)
    assert out.is_file() and out.read_bytes() == written.threemf
    parse_3mf_independent(out.read_bytes())


def test_3mf_p01_p02_p03_step_and_stl_real_geometry(part_runs):
    for name in PART_NAMES:
        run = part_runs[name]
        expected = np.array(ANALYTIC_BBOX_MM[name])
        vol_expected = float(run.measurement["volume"])

        res = export_3mf_from_step(run.build["step_path"], name=name)
        parsed = parse_3mf_independent(res.threemf)
        assert parsed["bad_edges"] == 0, f"{name} 3MF mesh must be closed oriented manifold"
        assert parsed["triangles"] > 100
        assert parsed["triangles"] == res.metadata["mesh"]["triangles"]
        assert parsed["vertex_count"] == res.metadata["mesh"]["vertices"]
        assert res.metadata["mesh"]["degenerate_triangles_dropped"] == 0
        err = np.abs(np.array(parsed["bbox"]["size"]) - expected)
        assert float(err.max()) <= 0.1, (name, parsed["bbox"]["size"], err.tolist())
        assert res.metadata["bbox_source_mm"]["size"] == pytest.approx(parsed["bbox"]["size"], abs=1e-6)
        assert parsed["volume_mm3"] > 0
        assert parsed["volume_mm3"] == pytest.approx(vol_expected, rel=0.02)
        assert res.metadata["source"]["format"] == "step"
        assert res.metadata["source"]["basename"] == "part.step"
        assert str(getattr(run, "artifact_dir", "")) not in json.dumps(res.metadata, ensure_ascii=False)
        assert export_3mf_from_step(run.build["step_path"], name=name).threemf == res.threemf

        res_stl = export_3mf_from_stl(run.build["stl_path"], name=name)
        parsed_s = parse_3mf_independent(res_stl.threemf)
        assert parsed_s["bad_edges"] == 0
        err_s = np.abs(np.array(parsed_s["bbox"]["size"]) - expected)
        assert float(err_s.max()) <= 0.1, (name, parsed_s["bbox"]["size"])
        assert parsed_s["volume_mm3"] == pytest.approx(vol_expected, rel=0.02)
        assert res_stl.metadata["source"]["format"] == "stl"
        assert res_stl.metadata["tessellation"] is None


def test_3mf_trimesh_crossread(part_runs):
    """可选交叉回读：trimesh 读 3MF 需要可选 XML 后端（lxml）；缺失时诚实 skip。"""
    trimesh = pytest.importorskip("trimesh")
    import importlib.util

    if importlib.util.find_spec("lxml") is None:
        pytest.skip("trimesh 3MF loader needs optional lxml which is not installed")
    res = export_3mf_from_step(part_runs["P01"].build["step_path"], name="P01")
    try:
        loaded = trimesh.load(io.BytesIO(res.threemf), file_type="3mf")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"trimesh 3MF loader unavailable: {type(exc).__name__}")
    if hasattr(loaded, "geometry"):
        geoms = list(loaded.geometry.values())
        assert len(geoms) == 1
        mesh = geoms[0]
    else:
        mesh = loaded
    assert len(mesh.faces) == res.metadata["mesh"]["triangles"] == 1708
    size = mesh.vertices.max(axis=0) - mesh.vertices.min(axis=0)
    assert size == pytest.approx([100.0, 60.0, 8.0], abs=0.1)


# =========================================================================== #
# 5) IGES：五段结构 + OCCT 真实回读 + 后端不可用 fail-closed
# =========================================================================== #
def test_iges_backend_probe_is_honest():
    probe = probe_iges_backend()
    assert set(probe) >= {"available", "backend", "reasons", "write_mode", "units"}
    if not probe["available"]:
        assert probe["reasons"] and probe["backend"] is None
    else:
        assert probe["reasons"] == [] and probe["units"] == "MM"


def test_iges_p01_p02_p03_real_export_and_independent_readback(part_runs, tmp_path):
    probe = probe_iges_backend()
    if not probe["available"]:  # pragma: no cover - 本环境可用
        pytest.skip("OCCT IGES backend unavailable in this environment")
    for name in PART_NAMES:
        run = part_runs[name]
        step = run.build["step_path"]
        expected = np.array(ANALYTIC_BBOX_MM[name])
        vol_expected = float(run.measurement["volume"])

        res = export_iges(step, name=name)
        raw = res.iges
        parsed = parse_iges_independent(raw)
        assert parsed["declared"] == {k: parsed["sections"][k] for k in ("S", "G", "D", "P")}
        assert parsed["entity_types"].get("186", 0) == 1, "MSBO B-rep solid entity required"
        assert parsed["entity_types"].get("510", 0) >= 1, "face entities required"
        # 解析几何实体（平面 190 / 圆柱 192 / 直线 110 / 圆弧 100）而非三角网格实体 106
        assert any(parsed["entity_types"].get(code, 0) > 0 for code in ("190", "192")), parsed["entity_types"]
        assert parsed["entity_types"].get("110", 0) > 0 and parsed["entity_types"].get("100", 0) > 0
        assert parsed["entity_types"].get("106", 0) == 0, "IGES must carry analytic B-rep, not a 106 mesh"
        assert parsed["sections"]["T"] == 1
        assert parsed["lines"] == res.metadata["iges"]["total_lines"]
        assert res.metadata["iges"]["bytes"] == len(raw) == res.byte_length
        assert res.metadata["iges"]["sha256"] == hashlib.sha256(raw).hexdigest()
        assert res.metadata["iges"]["entity_types"] == parsed["entity_types"]
        assert res.metadata["iges"]["timestamp_normalized_to"] == IGES_REFERENCE_DATE
        assert res.metadata["iges"]["timestamp_fields_replaced"] >= 1
        assert res.metadata["source"]["format"] == "step" and res.metadata["source"]["basename"] == "part.step"
        assert str(getattr(run, "artifact_dir", "")) not in json.dumps(res.metadata, ensure_ascii=False)
        assert str(getattr(run, "artifact_dir", "")) not in parsed["text"]

        # 独立 OCCT 回读（直接调用 IGESControl_Reader，不经导出模块）
        rb = _occt_read_iges_direct(raw, tmp_path, f"{name}.igs")
        assert rb["solids"] == 1, "IGES must transfer back to one closed solid"
        assert rb["is_valid"] is True
        assert rb["faces"] == res.metadata["brep_source"]["faces"]
        # 包围盒误差 ≤ 0.05 mm（B-rep 精确传输）
        err = np.abs(np.array(rb["bbox"]["size"]) - expected)
        assert float(err.max()) <= 0.05, (name, rb["bbox"]["size"], err.tolist())
        assert rb["bbox"]["size"] == pytest.approx(list(expected), abs=0.05)
        # 体积与源 B-rep 实测吻合（精确 B-rep 传输；实测相对误差 ~1e-10）
        assert rb["volume_mm3"] == pytest.approx(vol_expected, rel=1e-3)
        assert rb["volume_mm3"] == pytest.approx(res.metadata["brep_source"]["volume_mm3"], rel=1e-6)

        # 模块自带回读 helper 与独立回读一致
        helper = read_iges_metrics(raw, filename=f"{name}.igs")
        assert helper["ok"] is True and helper["solids"] == 1 and helper["is_valid"] is True
        assert helper["volume_mm3"] == pytest.approx(rb["volume_mm3"], rel=1e-9)

        # 模块内部五段自检与独立解析一致
        ins = inspect_iges_text(parsed["text"])
        assert ins["sections"] == parsed["sections"] and ins["entity_types"] == parsed["entity_types"]
        assert ins["malformed_lines"] == 0

        # 确定性：两次导出字节完全相同（日期字段已规范化）
        assert export_iges(step, name=name).iges == raw


def test_iges_rejects_mesh_bad_inputs_and_unavailable_backend(part_runs, tmp_path, monkeypatch):
    d = tmp_path / "negiges"
    d.mkdir()
    (d / "empty.step").write_text("", encoding="utf-8")
    (d / "corrupt.step").write_text("not a step file\n", encoding="utf-8")
    (d / "model.obj").write_text("v 0 0 0\n", encoding="utf-8")
    missing = d / "missing.step"

    with pytest.raises(ExportFormatError) as ei:
        export_iges(missing)
    assert ei.value.code == "FILE_NOT_FOUND"
    with pytest.raises(ExportFormatError) as ei:
        export_iges(d / "empty.step")
    assert ei.value.code == "EMPTY_FILE"
    with pytest.raises(ExportFormatError) as ei:
        export_iges(d / "corrupt.step")
    assert ei.value.code == "GEOMETRY_LOAD_FAILED"
    with pytest.raises(ExportFormatError) as ei:
        export_iges(d / "model.obj")
    assert ei.value.code == "UNSUPPORTED_FORMAT"

    # STL 网格源 → 明确拒绝（不能反推 B-rep）
    stl = part_runs["P01"].build["stl_path"]
    with pytest.raises(ExportFormatError) as ei:
        export_iges(stl)
    assert ei.value.code == "UNSUPPORTED_FORMAT"
    assert "STEP B-rep" in ei.value.message
    with pytest.raises(ExportFormatError) as ei:
        export_iges(stl, name="x")
    assert ei.value.code == "UNSUPPORTED_FORMAT"

    # 后端不可用 → fail-closed，不写任何文件
    import ais.export.iges as ig

    monkeypatch.setattr(
        ig,
        "probe_iges_backend",
        lambda: {"available": False, "backend": None, "reasons": ["occt_iges_backend_unavailable"], "write_mode": None, "units": None},
    )
    out = tmp_path / "should_not_exist.igs"
    with pytest.raises(ExportFormatError) as ei:
        ig.write_iges_file(out, part_runs["P01"].build["step_path"])
    assert ei.value.code == "EXPORT_BACKEND_UNAVAILABLE"
    assert ei.value.details.get("reasons") == ["occt_iges_backend_unavailable"]
    assert not out.exists()


# =========================================================================== #
# 6) DXF：ASCII R12 结构 + 投影包围盒 + 隐藏线 + ezdxf 交叉核对
# =========================================================================== #
def test_dxf_backend_probe_is_honest():
    probe = probe_dxf_backend()
    assert set(probe) >= {"available", "backend", "reasons", "projection"}
    if probe["available"]:
        assert probe["reasons"] == [] and probe["backend"]
    else:  # pragma: no cover
        assert probe["reasons"]


def test_dxf_p01_p02_p03_real_projection_and_readback(part_runs, tmp_path):
    if not probe_dxf_backend()["available"]:  # pragma: no cover
        pytest.skip("OCCT HLR projection backend unavailable in this environment")
    # top 视图的 2D 包围盒应等于零件 X/Y 外形尺寸
    top_expected = {"P01": [100.0, 60.0], "P02": [80.0, 50.0], "P03": [120.0, 120.0]}
    for name in PART_NAMES:
        run = part_runs[name]
        step = run.build["step_path"]
        res = export_dxf(step, view="top", name=name)
        raw = res.dxf
        parsed = parse_dxf_independent(raw)
        assert parsed["header"]["$ACADVER"] == ["AC1009"] == [DXF_VERSION]
        assert parsed["entities"] == {"LINE": parsed["line_count"]}
        assert parsed["line_count"] == res.metadata["dxf"]["line_count"] == res.metadata["dxf"]["entities"]["LINE"]
        assert parsed["line_count"] > 20
        assert parsed["used_layers"] == {"VISIBLE": parsed["line_count"]}
        assert parsed["bbox"]["size"] == pytest.approx(top_expected[name], abs=0.05), (name, parsed["bbox"]["size"])
        assert res.metadata["bbox_2d_mm"]["size"] == pytest.approx(parsed["bbox"]["size"], abs=1e-6)
        assert res.metadata["dxf"]["bytes"] == len(raw) == res.byte_length
        assert res.metadata["dxf"]["sha256"] == hashlib.sha256(raw).hexdigest()
        assert res.metadata["projection"]["view"] == "top"
        assert res.metadata["projection"]["visible_edges"] >= 4
        assert res.metadata["dxf"]["visible_line_count"] == parsed["line_count"]
        assert res.metadata["discretization"]["circle_segments_full"] == CIRCLE_SEGMENTS_FULL == 96
        assert res.metadata["discretization"]["circle_segments_arc"] == CIRCLE_SEGMENTS_ARC == 48
        assert res.metadata["discretization"]["other_curve_segments"] == OTHER_CURVE_SEGMENTS == 32
        assert res.metadata["source"]["format"] == "step" and res.metadata["source"]["basename"] == "part.step"
        assert str(getattr(run, "artifact_dir", "")) not in json.dumps(res.metadata, ensure_ascii=False)
        assert str(getattr(run, "artifact_dir", "")) not in parsed["text"]
        # 模块内置解析器与独立解析器一致
        inner = parse_dxf_bytes(raw)
        assert inner["line_count"] == parsed["line_count"]
        assert inner["bbox_2d"]["size"] == pytest.approx(parsed["bbox"]["size"], abs=1e-9)
        # 确定性
        assert export_dxf(step, view="top", name=name).dxf == raw

    # 其它视角：front 对 P01 = 100×8；P02 front = 80×60，right = 50×60
    r01 = export_dxf(part_runs["P01"].build["step_path"], view="front")
    p01 = parse_dxf_independent(r01.dxf)
    assert p01["bbox"]["size"] == pytest.approx([100.0, 8.0], abs=0.05)
    r02f = export_dxf(part_runs["P02"].build["step_path"], view="front")
    assert parse_dxf_independent(r02f.dxf)["bbox"]["size"] == pytest.approx([80.0, 60.0], abs=0.05)
    r02r = export_dxf(part_runs["P02"].build["step_path"], view="right")
    assert parse_dxf_independent(r02r.dxf)["bbox"]["size"] == pytest.approx([50.0, 60.0], abs=0.05)
    riso = export_dxf(part_runs["P01"].build["step_path"], view="iso")
    piso = parse_dxf_independent(riso.dxf)
    assert piso["line_count"] > 20 and all(math.isfinite(x) for x in piso["bbox"]["size"])

    # 隐藏线：P02 顶视图有隐藏边，include_hidden=True 应写入 HIDDEN 图层
    r_hidden = export_dxf(part_runs["P02"].build["step_path"], view="top", include_hidden=True)
    ph = parse_dxf_independent(r_hidden.dxf)
    assert r_hidden.metadata["dxf"]["hidden_line_count"] > 0
    assert ph["used_layers"].get("HIDDEN", 0) == r_hidden.metadata["dxf"]["hidden_line_count"]
    assert ph["line_count"] == r_hidden.metadata["dxf"]["visible_line_count"] + r_hidden.metadata["dxf"]["hidden_line_count"]
    assert "VISIBLE" in ph["used_layers"] and "HIDDEN" in ph["used_layers"]

    # 写文件
    out = tmp_path / "p01.dxf"
    written = write_dxf_file(out, part_runs["P01"].build["step_path"])
    assert out.is_file() and out.read_bytes() == written.dxf


def test_dxf_ezdxf_crosscheck(part_runs, tmp_path):
    ezdxf = pytest.importorskip("ezdxf")
    if not probe_dxf_backend()["available"]:  # pragma: no cover
        pytest.skip("OCCT HLR projection backend unavailable in this environment")
    for name in PART_NAMES:
        res = export_dxf(part_runs[name].build["step_path"], view="top", include_hidden=True, name=name)
        out = tmp_path / f"{name}.dxf"
        out.write_bytes(res.dxf)
        doc = ezdxf.readfile(str(out))
        assert doc.dxfversion == "AC1009"
        msp = list(doc.modelspace())
        assert all(e.dxftype() == "LINE" for e in msp)
        assert len(msp) == res.metadata["dxf"]["line_count"]
        audit = doc.audit()
        assert len(audit.errors) == 0, [str(e.message) for e in audit.errors][:5]
        layer_names = {layer.dxf.name for layer in doc.layers}
        assert {"0", "VISIBLE", "HIDDEN"} <= layer_names
        xs: list[float] = []
        ys: list[float] = []
        for e in msp:
            xs.extend([e.dxf.start.x, e.dxf.end.x])
            ys.extend([e.dxf.start.y, e.dxf.end.y])
        size = [max(xs) - min(xs), max(ys) - min(ys)]
        assert size == pytest.approx(res.metadata["bbox_2d_mm"]["size"], abs=1e-5)
        used = {e.dxf.layer for e in msp}
        assert used <= {"VISIBLE", "HIDDEN"}


def test_dxf_rejects_mesh_bad_inputs_and_unavailable_backend(part_runs, tmp_path, monkeypatch):
    d = tmp_path / "negdxf"
    d.mkdir()
    (d / "empty.step").write_text("", encoding="utf-8")
    (d / "corrupt.step").write_text("not a step file\n", encoding="utf-8")
    (d / "model.obj").write_text("v 0 0 0\n", encoding="utf-8")
    missing = d / "missing.step"

    with pytest.raises(ExportFormatError) as ei:
        export_dxf(missing)
    assert ei.value.code == "FILE_NOT_FOUND"
    with pytest.raises(ExportFormatError) as ei:
        export_dxf(d / "empty.step")
    assert ei.value.code == "EMPTY_FILE"
    with pytest.raises(ExportFormatError) as ei:
        export_dxf(d / "corrupt.step")
    assert ei.value.code == "GEOMETRY_LOAD_FAILED"
    with pytest.raises(ExportFormatError) as ei:
        export_dxf(d / "model.obj")
    assert ei.value.code == "UNSUPPORTED_FORMAT"

    # STL 源拒绝
    stl = part_runs["P01"].build["stl_path"]
    with pytest.raises(ExportFormatError) as ei:
        export_dxf(stl)
    assert ei.value.code == "UNSUPPORTED_FORMAT"
    assert "STEP B-rep" in ei.value.message

    # 非法 view
    step = part_runs["P01"].build["step_path"]
    with pytest.raises(ExportFormatError) as ei:
        export_dxf_from_step(step, view="bottom")
    assert ei.value.code == "INVALID_PARAMETER"

    # 后端不可用 → fail-closed
    import ais.export.dxf as dx

    monkeypatch.setattr(
        dx,
        "probe_dxf_backend",
        lambda: {"available": False, "backend": None, "reasons": ["build123d_unavailable"], "projection": None},
    )
    out = tmp_path / "should_not_exist.dxf"
    with pytest.raises(ExportFormatError) as ei:
        dx.write_dxf_file(out, step)
    assert ei.value.code == "EXPORT_BACKEND_UNAVAILABLE"
    assert ei.value.details.get("reasons") == ["build123d_unavailable"]
    assert not out.exists()


# =========================================================================== #
# 7) HTTP API：GET formats / POST 4 格式 / dwg 拒收 / 路径安全 / 项目与夹具
# =========================================================================== #
def _assert_error(resp, status: int, code: str, *, leak: tuple[str, ...] = ()):
    assert resp.status_code == status, (resp.status_code, resp.text[:300])
    body = resp.json()
    assert body["ok"] is False and body["error"]["code"] == code
    assert body["error"]["message"]
    for token in leak:
        assert token not in resp.text, f"response leaked path token {token!r}"


def test_api_export_formats_list_and_dwg_rejected(tmp_path, monkeypatch):
    monkeypatch.delenv("AIS_EXPORT_ALLOWED_ROOTS", raising=False)
    app, tc = _make_app(tmp_path, roots=[tmp_path])
    r = tc.get("/api/v2/export/formats")
    assert r.status_code == 200, r.text
    doc = r.json()
    assert doc["ok"] is True and doc["module"] == "export_formats"
    assert [f["format"] for f in doc["formats"]] == list(EXPORT_FORMAT_ORDER)
    idx = doc["format_index"]
    assert len(idx) == 8
    for fmt in ("step", "stl", "glb", "obj", "3mf", "iges", "dxf"):
        assert idx[fmt]["status"] == "available" and idx[fmt]["available"] is True
    dwg = idx["dwg"]
    assert dwg["available"] is False and dwg["status"] == "unavailable"
    assert dwg["reasons"] == ["dwg_proprietary_format_no_open_writer"]
    assert dwg["endpoint"] is None
    assert "dwg_proprietary_format_no_open_writer" in r.text

    # POST /api/v2/export/dwg 任何调用都诚实拒收（501），绝不返回 DXF 冒充
    for kwargs in ({}, {"json": {"step_path": "/x/y.step"}}, {"json": {"fixture": "P01"}}):
        r_dwg = tc.post("/api/v2/export/dwg", **kwargs)
        assert r_dwg.status_code == 501, r_dwg.text
        body = r_dwg.json()
        assert body["ok"] is False
        assert body["error"]["code"] == "FORMAT_UNAVAILABLE"
        assert body["error"]["reasons"] == ["dwg_proprietary_format_no_open_writer"]
        assert "DXF" in body["error"]["message"] and "never written as .dwg" in body["error"]["message"]
        assert r_dwg.headers.get("content-type", "").startswith("application/json")


def test_api_export_obj_raw_headers_meta_stl_and_tolerance(api_env, monkeypatch):
    monkeypatch.delenv("AIS_EXPORT_ALLOWED_ROOTS", raising=False)
    tc = api_env["tc"]
    step = api_env["step"]
    stl = api_env["stl"]

    r = tc.post("/api/v2/export/obj", json={"step_path": str(step)})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].split(";")[0] == OBJ_MEDIA_TYPE == "model/obj"
    assert r.headers["content-disposition"] == 'attachment; filename="plate_40x30x10.obj"'
    assert r.headers["x-content-type-options"] == "nosniff"
    raw = r.content
    parsed = parse_obj_text(raw)
    geo = validate_obj_mesh(parsed)
    assert geo["bad_edges"] == 0 and geo["triangles"] == 12 and geo["vertices"] == 8
    assert geo["bbox"]["size"] == pytest.approx([40.0, 30.0, 10.0], abs=0.05)
    assert geo["volume_mm3"] == pytest.approx(12000.0, rel=1e-4)
    assert r.headers["x-ais-export-format"] == "obj"
    assert r.headers["x-ais-export-bytes"] == str(len(raw))
    assert r.headers["x-ais-export-sha256"] == hashlib.sha256(raw).hexdigest()
    assert r.headers["x-ais-export-vertices"] == str(geo["vertices"])
    assert r.headers["x-ais-export-triangles"] == str(geo["triangles"]) == "12"
    assert [float(x) for x in r.headers["x-ais-export-bbox-mm"].split(",")] == pytest.approx([40.0, 30.0, 10.0], abs=0.05)
    assert str(api_env["allowed"]) not in raw.decode("utf-8")
    # 确定性
    assert tc.post("/api/v2/export/obj", json={"step_path": str(step)}).content == raw

    # ?meta=1 JSON，不返回字节
    r_meta = tc.post("/api/v2/export/obj?meta=1", json={"step_path": str(step)})
    assert r_meta.status_code == 200, r_meta.text
    meta = r_meta.json()
    assert meta["ok"] is True and meta["module"] == "obj_export"
    assert meta["download"] == {"filename": "plate_40x30x10.obj", "media_type": "model/obj"}
    assert meta["mesh"]["faces"] == 12 and meta["mesh"]["vertices"] == 8
    assert meta["source"]["basename"] == "plate_40x30x10.step"
    assert "obj_base64" not in r_meta.text and "PK" not in r_meta.text[:2]
    assert all(not isinstance(v, (bytes, bytearray)) for v in meta.values())

    # STL 源
    r_stl = tc.post("/api/v2/export/obj?meta=1", json={"stl_path": str(stl)})
    assert r_stl.status_code == 200, r_stl.text
    b_stl = r_stl.json()
    assert b_stl["source"]["format"] == "stl" and b_stl["tessellation"] is None
    assert b_stl["mesh"]["faces"] == 12
    r_stl_raw = tc.post("/api/v2/export/obj", json={"stl_path": str(stl)})
    assert r_stl_raw.status_code == 200
    validate_obj_mesh(parse_obj_text(r_stl_raw.content))

    # 显式 STEP 容差透传（更细 → 更多三角面）
    r_fine = tc.post("/api/v2/export/obj?meta=1", json={"step_path": str(step), "linear_tolerance_mm": 0.01, "angular_tolerance_rad": 0.05})
    assert r_fine.status_code == 200 and r_fine.json()["tessellation"]["angular_tolerance_rad"] == 0.05

    # STL 给容差 / OBJ 不支持 view / 非法容差 → 422
    _assert_error(tc.post("/api/v2/export/obj", json={"stl_path": str(stl), "linear_tolerance_mm": 0.05}), 422, "INVALID_PARAMETER")
    _assert_error(tc.post("/api/v2/export/obj", json={"step_path": str(step), "view": "top"}), 422, "INVALID_PARAMETER")
    _assert_error(tc.post("/api/v2/export/obj", json={"step_path": str(step), "include_hidden": True}), 422, "INVALID_PARAMETER")
    _assert_error(tc.post("/api/v2/export/obj", json={"step_path": str(step), "linear_tolerance_mm": 99}), 422, "INVALID_PARAMETER")


def test_api_export_3mf_raw_headers_meta_and_stl(api_env, monkeypatch):
    monkeypatch.delenv("AIS_EXPORT_ALLOWED_ROOTS", raising=False)
    tc = api_env["tc"]
    step = api_env["step"]
    stl = api_env["stl"]

    r = tc.post("/api/v2/export/3mf", json={"step_path": str(step)})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].split(";")[0] == THREEMF_MEDIA_TYPE == "model/3mf"
    assert r.headers["content-disposition"] == 'attachment; filename="plate_40x30x10.3mf"'
    raw = r.content
    parsed = parse_3mf_independent(raw)
    assert parsed["triangles"] == 12 and parsed["vertex_count"] == 8 and parsed["bad_edges"] == 0
    assert parsed["bbox"]["size"] == pytest.approx([40.0, 30.0, 10.0], abs=0.05)
    assert parsed["volume_mm3"] == pytest.approx(12000.0, rel=1e-4)
    assert r.headers["x-ais-export-format"] == "3mf"
    assert r.headers["x-ais-export-bytes"] == str(len(raw))
    assert r.headers["x-ais-export-sha256"] == hashlib.sha256(raw).hexdigest()
    assert r.headers["x-ais-export-vertices"] == "8"
    assert r.headers["x-ais-export-triangles"] == "12"
    assert [float(x) for x in r.headers["x-ais-export-bbox-mm"].split(",")] == pytest.approx([40.0, 30.0, 10.0], abs=0.05)
    assert tc.post("/api/v2/export/3mf", json={"step_path": str(step)}).content == raw

    r_meta = tc.post("/api/v2/export/3mf?meta=1", json={"step_path": str(step)})
    assert r_meta.status_code == 200, r_meta.text
    meta = r_meta.json()
    assert meta["ok"] is True and meta["module"] == "threemf_export"
    assert meta["download"] == {"filename": "plate_40x30x10.3mf", "media_type": "model/3mf"}
    assert meta["mesh"]["triangles"] == 12 and meta["threemf"]["entries"] == ["[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model"]

    r_stl = tc.post("/api/v2/export/3mf", json={"stl_path": str(stl)})
    assert r_stl.status_code == 200, r_stl.text
    parse_3mf_independent(r_stl.content)
    # 容差只对 STEP 生效
    _assert_error(tc.post("/api/v2/export/3mf", json={"stl_path": str(stl), "angular_tolerance_rad": 0.05}), 422, "INVALID_PARAMETER")
    _assert_error(tc.post("/api/v2/export/3mf", json={"step_path": str(step), "view": "top"}), 422, "INVALID_PARAMETER")


def test_api_export_iges_and_dxf_raw_headers_meta_and_directions(api_env, tmp_path, monkeypatch):
    monkeypatch.delenv("AIS_EXPORT_ALLOWED_ROOTS", raising=False)
    tc = api_env["tc"]
    step = api_env["step"]
    stl = api_env["stl"]

    # ---- IGES ----
    r = tc.post("/api/v2/export/iges", json={"step_path": str(step)})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].split(";")[0] == "model/iges"
    assert r.headers["content-disposition"] == 'attachment; filename="plate_40x30x10.igs"'
    raw = r.content
    parsed = parse_iges_independent(raw)
    assert parsed["entity_types"].get("186", 0) == 1
    rb = _occt_read_iges_direct(raw, tmp_path, "api_plate.igs")
    assert rb["solids"] == 1 and rb["is_valid"] is True
    assert rb["bbox"]["size"] == pytest.approx([40.0, 30.0, 10.0], abs=0.05)
    assert rb["volume_mm3"] == pytest.approx(12000.0, rel=1e-3)
    assert r.headers["x-ais-export-format"] == "iges"
    assert r.headers["x-ais-export-bytes"] == str(len(raw))
    assert r.headers["x-ais-export-sha256"] == hashlib.sha256(raw).hexdigest()
    assert r.headers["x-ais-export-faces"] == str(rb["faces"])
    assert r.headers["x-ais-export-solids"] == "1"
    assert [float(x) for x in r.headers["x-ais-export-bbox-mm"].split(",")] == pytest.approx([40.0, 30.0, 10.0], abs=0.05)
    assert str(api_env["allowed"]).encode() not in raw
    assert tc.post("/api/v2/export/iges", json={"step_path": str(step)}).content == raw
    meta_i = tc.post("/api/v2/export/iges?meta=1", json={"step_path": str(step)}).json()
    assert meta_i["ok"] is True and meta_i["module"] == "iges_export"
    assert meta_i["download"] == {"filename": "plate_40x30x10.igs", "media_type": "model/iges"}
    assert meta_i["iges"]["sections"]["T"] == 1
    # IGES：STL 源 / 容差 / view → 422
    _assert_error(tc.post("/api/v2/export/iges", json={"stl_path": str(stl)}), 422, "UNSUPPORTED_FORMAT")
    _assert_error(tc.post("/api/v2/export/iges", json={"step_path": str(step), "linear_tolerance_mm": 0.05}), 422, "INVALID_PARAMETER")
    _assert_error(tc.post("/api/v2/export/iges", json={"step_path": str(step), "view": "top"}), 422, "INVALID_PARAMETER")

    # ---- DXF ----
    r_d = tc.post("/api/v2/export/dxf", json={"step_path": str(step)})
    assert r_d.status_code == 200, r_d.text
    assert r_d.headers["content-type"].split(";")[0] == "image/vnd.dxf"
    assert r_d.headers["content-disposition"] == 'attachment; filename="plate_40x30x10.dxf"'
    raw_d = r_d.content
    pd = parse_dxf_independent(raw_d)
    assert pd["header"]["$ACADVER"] == ["AC1009"]
    assert pd["bbox"]["size"] == pytest.approx([40.0, 30.0], abs=0.05)
    assert r_d.headers["x-ais-export-format"] == "dxf"
    assert r_d.headers["x-ais-export-bytes"] == str(len(raw_d))
    assert r_d.headers["x-ais-export-sha256"] == hashlib.sha256(raw_d).hexdigest()
    assert r_d.headers["x-ais-export-lines"] == str(pd["line_count"])
    assert r_d.headers["x-ais-export-view"] == "top"
    assert [float(x) for x in r_d.headers["x-ais-export-bbox-mm"].split(",")] == pytest.approx([40.0, 30.0], abs=0.05)
    assert str(api_env["allowed"]) not in raw_d.decode("ascii")
    assert tc.post("/api/v2/export/dxf", json={"step_path": str(step)}).content == raw_d
    meta_d = tc.post("/api/v2/export/dxf?meta=1", json={"step_path": str(step)}).json()
    assert meta_d["ok"] is True and meta_d["module"] == "dxf_export"
    assert meta_d["download"] == {"filename": "plate_40x30x10.dxf", "media_type": "image/vnd.dxf"}
    assert meta_d["projection"]["view"] == "top"

    # view / include_hidden 参数
    r_front = tc.post("/api/v2/export/dxf?meta=1", json={"step_path": str(step), "view": "front"})
    assert r_front.status_code == 200, r_front.text
    bf = r_front.json()
    assert bf["projection"]["view"] == "front"
    assert bf["bbox_2d_mm"]["size"] == pytest.approx([40.0, 10.0], abs=0.05)
    r_hidden = tc.post("/api/v2/export/dxf?meta=1", json={"step_path": str(step), "include_hidden": True})
    assert r_hidden.status_code == 200
    assert r_hidden.json()["projection"]["include_hidden"] is True
    _assert_error(tc.post("/api/v2/export/dxf", json={"step_path": str(step), "view": "bottom"}), 422, "INVALID_PARAMETER")
    _assert_error(tc.post("/api/v2/export/dxf", json={"stl_path": str(stl)}), 422, "UNSUPPORTED_FORMAT")
    _assert_error(tc.post("/api/v2/export/dxf", json={"step_path": str(step), "linear_tolerance_mm": 0.05}), 422, "INVALID_PARAMETER")


def test_api_export_formats_path_safety_and_missing_inputs(api_env, tmp_path, monkeypatch):
    monkeypatch.delenv("AIS_EXPORT_ALLOWED_ROOTS", raising=False)
    tc = api_env["tc"]
    allowed = api_env["allowed"]
    step = api_env["step"]

    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.step"
    secret.write_bytes(step.read_bytes())

    for fmt in C2_EXPORT_FORMATS:
        url = f"/api/v2/export/{fmt}"
        # 路径穿越 / 控制字符 / 相对路径
        _assert_error(
            tc.post(url, json={"step_path": str(allowed / ".." / "outside" / "secret.step")}),
            400,
            "PATH_TRAVERSAL_DETECTED",
            leak=(str(outside), str(allowed), "secret.step"),
        )
        _assert_error(tc.post(url, json={"step_path": str(step) + "\n"}), 400, "PATH_TRAVERSAL_DETECTED")
        _assert_error(tc.post(url, json={"step_path": str(step).replace("plate_", "plate_\x00")}), 400, "PATH_TRAVERSAL_DETECTED")
        _assert_error(tc.post(url, json={"step_path": "relative/part.step"}), 400, "INVALID_PATH")
        # 白名单外 → 403
        _assert_error(tc.post(url, json={"step_path": str(secret)}), 403, "PATH_NOT_ALLOWED", leak=(str(outside),))
        _assert_error(tc.post(url, json={"step_path": "/etc/passwd"}), 403, "PATH_NOT_ALLOWED")
        _assert_error(tc.post(url, json={"stl_path": str(secret)}), 403, "PATH_NOT_ALLOWED", leak=(str(outside),))
        # 白名单内符号链接指向白名单外 → resolve 后 403
        link = allowed / f"link_{fmt}.step"
        link.symlink_to(secret)
        _assert_error(tc.post(url, json={"step_path": str(link)}), 403, "PATH_NOT_ALLOWED", leak=(str(outside),))
        # 白名单内文件问题（不泄露目录）
        _assert_error(tc.post(url, json={"step_path": str(allowed / "missing.step")}), 404, "FILE_NOT_FOUND", leak=(str(allowed),))
        empty = allowed / f"empty_{fmt}.step"
        empty.write_bytes(b"")
        _assert_error(tc.post(url, json={"step_path": str(empty)}), 422, "EMPTY_FILE", leak=(str(allowed),))
        corrupt = allowed / f"corrupt_{fmt}.step"
        corrupt.write_text("this is not a STEP file\n", encoding="utf-8")
        _assert_error(tc.post(url, json={"step_path": str(corrupt)}), 422, "GEOMETRY_LOAD_FAILED", leak=(str(allowed),))
        # 组合 / 参数校验
        _assert_error(tc.post(url, json={}), 422, "MISSING_GEOMETRY_INPUT")
        _assert_error(tc.post(url, json={"step_path": str(step), "stl_path": str(api_env["stl"])}), 422, "INVALID_REQUEST")
        _assert_error(tc.post(url, json={"project_id": "x"}), 422, "INVALID_PROJECT_REFERENCE")
        _assert_error(tc.post(url, json={"version": 1}), 422, "INVALID_PROJECT_REFERENCE")
        for bad in ("P99", "P00", "P11", "../P01", "p01;rm"):
            _assert_error(tc.post(url, json={"fixture": bad}), 404, "FIXTURE_NOT_FOUND")
        # 后缀错误
        notstep = allowed / f"model_{fmt}.obj"
        notstep.write_text("v 0 0 0\n", encoding="utf-8")
        _assert_error(tc.post(url, json={"step_path": str(notstep)}), 422, "UNSUPPORTED_FORMAT")
        _assert_error(tc.post(url, json={"stl_path": str(step)}), 422, "UNSUPPORTED_FORMAT")
        if fmt in ("obj", "3mf"):
            garbage_stl = allowed / f"garbage_{fmt}.stl"
            garbage_stl.write_bytes(b"not an stl\n" * 3)
            _assert_error(tc.post(url, json={"stl_path": str(garbage_stl)}), 422, "EMPTY_MESH")
            # 无效 OBJ 数据不会出现在响应里
        # 错误响应绝不是二进制流
        resp = tc.post(url, json={"step_path": str(secret)})
        assert not resp.headers.get("content-type", "").startswith(("model/", "image/"))


def test_api_export_project_version_and_controlled_fixture(tmp_path, part_runs, monkeypatch):
    monkeypatch.delenv("AIS_EXPORT_ALLOWED_ROOTS", raising=False)
    app, tc = _make_app(tmp_path, roots=[tmp_path])
    store = app.state.store
    store.create_project("C2 导出 API 测试", project_id="c2-demo")
    run1 = part_runs["P01"]
    store.save_version(
        "c2-demo",
        1,
        spec=load_spec("P01"),
        script=load_script("P01"),
        artifacts={"step": run1.build["step_path"], "stl": run1.build["stl_path"]},
        measure=run1.measurement,
        checks=run1.checks,
    )
    store.save_version(
        "c2-demo", 2, spec=load_spec("P01"), script=load_script("P01"), artifacts={"stl": run1.build["stl_path"]}
    )

    # 已建版本 v1（有 STEP）：4 格式全部可导
    r_obj = tc.post("/api/v2/export/obj", json={"project_id": "c2-demo", "version": 1})
    assert r_obj.status_code == 200, r_obj.text
    assert r_obj.headers["content-disposition"] == 'attachment; filename="c2-demo_v1_part.obj"'
    g = validate_obj_mesh(parse_obj_text(r_obj.content))
    assert g["bad_edges"] == 0 and np.abs(np.array(g["bbox"]["size"]) - [100.0, 60.0, 8.0]).max() <= 0.1

    r_3mf = tc.post("/api/v2/export/3mf", json={"project_id": "c2-demo", "version": 1})
    assert r_3mf.status_code == 200, r_3mf.text
    p3 = parse_3mf_independent(r_3mf.content)
    assert np.abs(np.array(p3["bbox"]["size"]) - [100.0, 60.0, 8.0]).max() <= 0.1

    r_iges = tc.post("/api/v2/export/iges", json={"project_id": "c2-demo", "version": 1})
    assert r_iges.status_code == 200, r_iges.text
    parse_iges_independent(r_iges.content)
    assert r_iges.headers["content-disposition"] == 'attachment; filename="c2-demo_v1_part.igs"'

    r_dxf = tc.post("/api/v2/export/dxf", json={"project_id": "c2-demo", "version": 1})
    assert r_dxf.status_code == 200, r_dxf.text
    pd = parse_dxf_independent(r_dxf.content)
    assert pd["bbox"]["size"] == pytest.approx([100.0, 60.0], abs=0.05)

    # v2 只有 STL：obj/3mf 可导出（回退 STL），iges/dxf 明确 422
    r_obj2 = tc.post("/api/v2/export/obj?meta=1", json={"project_id": "c2-demo", "version": 2})
    assert r_obj2.status_code == 200, r_obj2.text
    assert r_obj2.json()["source"]["format"] == "stl"
    for fmt in ("iges", "dxf"):
        _assert_error(tc.post(f"/api/v2/export/{fmt}", json={"project_id": "c2-demo", "version": 2}), 422, "UNSUPPORTED_FORMAT")
    _assert_error(tc.post("/api/v2/export/obj", json={"project_id": "c2-demo", "version": 99}), 404, "VERSION_NOT_FOUND")
    _assert_error(tc.post("/api/v2/export/iges", json={"project_id": "nope", "version": 1}), 404, "PROJECT_NOT_FOUND")
    _assert_error(tc.post("/api/v2/export/dxf", json={"project_id": "../evil", "version": 1}), 422, "INVALID_PROJECT_REFERENCE")

    # 受控夹具 P01：4 格式均真建 STEP 后导出
    for fmt in C2_EXPORT_FORMATS:
        r_fx = tc.post(f"/api/v2/export/{fmt}", json={"fixture": "P01"})
        assert r_fx.status_code == 200, (fmt, r_fx.text[:300])
        assert r_fx.headers["content-disposition"] == f'attachment; filename="fixture_P01.{dict(obj="obj", **{"3mf": "3mf"}, iges="igs", dxf="dxf")[fmt]}"'
        if fmt == "obj":
            gg = validate_obj_mesh(parse_obj_text(r_fx.content))
            assert gg["bad_edges"] == 0 and np.abs(np.array(gg["bbox"]["size"]) - [100.0, 60.0, 8.0]).max() <= 0.1
        elif fmt == "3mf":
            pp = parse_3mf_independent(r_fx.content)
            assert np.abs(np.array(pp["bbox"]["size"]) - [100.0, 60.0, 8.0]).max() <= 0.1
        elif fmt == "iges":
            parse_iges_independent(r_fx.content)
        else:
            dd = parse_dxf_independent(r_fx.content)
            assert dd["bbox"]["size"] == pytest.approx([100.0, 60.0], abs=0.05)


def test_api_legacy_glb_endpoint_unaffected_by_c2(api_env, monkeypatch):
    monkeypatch.delenv("AIS_EXPORT_ALLOWED_ROOTS", raising=False)
    tc = api_env["tc"]
    r = tc.post("/api/v2/export/glb", json={"step_path": str(api_env["step"])})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].split(";")[0] == "model/gltf-binary"
    assert r.content[:4] == b"glTF"
    magic, version, total = struct.unpack_from("<III", r.content, 0)
    assert magic == 0x46546C67 and version == 2 and total == len(r.content)
    assert r.headers["x-ais-glb-bytes"] == str(len(r.content))
    # 新端点不与既有 /export/glb 冲突：formats 列表仍把 glb 列为既有端点
    doc = tc.get("/api/v2/export/formats").json()
    assert doc["format_index"]["glb"]["endpoint"] == "POST /api/v2/export/glb"


def test_api_export_backend_unavailable_returns_503(api_env, part_runs, monkeypatch):
    """后端不可用时 API 诚实 503 EXPORT_BACKEND_UNAVAILABLE，不返回假文件。"""
    monkeypatch.delenv("AIS_EXPORT_ALLOWED_ROOTS", raising=False)
    tc = api_env["tc"]
    step = str(api_env["step"])
    import ais.export.dxf as dx
    import ais.export.iges as ig

    fake_unavail = lambda: {"available": False, "backend": None, "reasons": ["backend_missing"], "write_mode": None, "units": None}
    monkeypatch.setattr(ig, "probe_iges_backend", fake_unavail)
    r_iges = tc.post("/api/v2/export/iges", json={"step_path": step})
    _assert_error(r_iges, 503, "EXPORT_BACKEND_UNAVAILABLE")
    assert r_iges.json()["error"]["reasons"] == ["backend_missing"]

    monkeypatch.setattr(
        dx,
        "probe_dxf_backend",
        lambda: {"available": False, "backend": None, "reasons": ["backend_missing"], "projection": None},
    )
    r_dxf = tc.post("/api/v2/export/dxf", json={"step_path": step})
    _assert_error(r_dxf, 503, "EXPORT_BACKEND_UNAVAILABLE")
    assert r_dxf.json()["error"]["reasons"] == ["backend_missing"]
    # 未受影响格式仍正常
    assert tc.post("/api/v2/export/obj", json={"step_path": step}).status_code == 200
