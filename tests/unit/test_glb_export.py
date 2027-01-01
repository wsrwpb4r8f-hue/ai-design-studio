"""选项 B 第二棒：GLB（glTF 2.0 Binary）3D 导出与独立校验单测。

覆盖：
  * **独立二进制解析器**（本文件自写 ``struct`` 解析，不调用导出模块的任何解析代码）：
    GLB 头（magic ``0x46546C67`` / version 2 / 总长）、chunk0 JSON + chunk1 BIN 的顺序与
    4 字节对齐、JSON 空格补齐（≤3 字节）、BIN 零补齐（≤3 字节）、``buffers[0].byteLength``
    为未补齐长度；
  * **glTF 2.0 结构校验**：asset.version=="2.0"、scene/node/mesh/primitive（mode 4）、
    accessor 与 bufferView 的偏移/长度/对齐、POSITION 的 ``min/max`` 与实际 float32 数据
    精确一致、NORMAL 单位长度、平面法线与三角面几何一致、索引不越界、无退化三角形、
    ≤65535 顶点用 UNSIGNED_SHORT / 超过用 UNSIGNED_INT；
  * **真实 P01 / P02 / P03 STEP（及 STL）**：三角面数 > 0、顶点索引不越界、包围盒与源几何
    误差 ≤ 0.1 mm（按 ``unit_scale`` 换算）、三角化有向体积与 B-rep 体积吻合；
  * **单位/轴向**：默认 ``unit_scale=0.001``（mm→m）、``unit_scale=1.0`` 保留 mm、
    ``up_axis="Y"`` 的 ``(x,y,z)->(x,z,-y)`` 纯旋转与包围盒换算；
  * **材质预设**：真实材料参考值（铝合金 / 304 / Q235 / 黄铜 / 钛合金 / PLA 哑光）的
    ``pbrMetallicRoughness`` 校验、sRGB↔linear 换算、别名与未知材质；
  * **负例**：缺文件 / 空文件 / 损坏输入 / 空网格 / 越界索引 / NaN / 退化面 / 不支持后缀
    全部结构化拒绝，不返回假立方体、不泄露本机目录路径；
  * **HTTP API**（``POST /api/v2/export/glb``）：200 ``model/gltf-binary`` 字节流 +
    ``X-AIS-GLB-*`` 头、``?meta=1`` 摘要、``stl_path`` / 已建 ``project_id+version`` /
    受控夹具 ``fixture``；路径穿越（``..`` / 控制字符 / 相对路径 / 符号链接逃逸 /
    白名单外路径 403）全部安全拦截且不回显路径；既有端点不受影响。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import struct
from pathlib import Path

import build123d as bd
import numpy as np
import pytest
from conftest import load_script, load_spec
from fastapi.testclient import TestClient

from ais.config import load_settings
from ais.export.glb import (
    CHUNK_TYPE_BIN,
    CHUNK_TYPE_JSON,
    COMPONENT_FLOAT,
    COMPONENT_UNSIGNED_INT,
    COMPONENT_UNSIGNED_SHORT,
    DEFAULT_ANGULAR_TOLERANCE_RAD,
    DEFAULT_LINEAR_TOLERANCE_MM,
    DEFAULT_UNIT_SCALE,
    GLB_MAGIC,
    GLB_VERSION,
    MATERIAL_PRESETS,
    GlbExportError,
    export_glb,
    export_glb_from_mesh,
    export_glb_from_step,
    export_glb_from_stl,
    linear_to_srgb,
    resolve_material,
    srgb_to_linear,
    write_glb_file,
)
from ais.server import create_app

# --------------------------------------------------------------------------- #
# 独立 GLB / glTF 解析与校验（仅 stdlib struct/json + numpy，不依赖导出模块实现）
# --------------------------------------------------------------------------- #
_CTYPE_DTYPES = {5126: "<f4", 5123: "<u2", 5125: "<u4"}
_CTYPE_SIZES = {5126: 4, 5123: 2, 5125: 4}
_TYPE_COMPS = {"SCALAR": 1, "VEC3": 3}


def parse_glb(raw: bytes) -> tuple[dict, bytes, dict]:
    """严格解析 GLB 容器；返回 (JSON 文档, 未补齐的 BIN buffer 字节, 容器信息)。"""
    assert isinstance(raw, (bytes, bytearray)) and len(raw) >= 20
    magic, version, total = struct.unpack_from("<III", raw, 0)
    assert magic == GLB_MAGIC == 0x46546C67
    assert version == GLB_VERSION == 2
    assert total == len(raw), "header length must equal actual byte length"

    chunks: list[tuple[int, bytes]] = []
    off = 12
    while off < total:
        assert off + 8 <= total
        clen, ctype = struct.unpack_from("<II", raw, off)
        off += 8
        assert clen > 0 and clen % 4 == 0, "chunk length must be a positive multiple of 4"
        assert off + clen <= total
        chunks.append((ctype, raw[off : off + clen]))
        off += clen
    assert off == total, "chunks must tile the file exactly"
    assert [c[0] for c in chunks] == [CHUNK_TYPE_JSON, CHUNK_TYPE_BIN]

    json_chunk = chunks[0][1]
    bin_chunk = chunks[1][1]
    stripped = json_chunk.rstrip(b" ")
    json_pad = len(json_chunk) - len(stripped)
    assert 0 <= json_pad <= 3, "JSON chunk padding must be at most 3 spaces"
    assert json_chunk == stripped + b" " * json_pad, "JSON chunk padding must be spaces (0x20)"
    text = stripped.decode("utf-8")  # 必须是无 BOM 的 UTF-8
    assert not text.startswith("\ufeff")
    doc = json.loads(text)
    assert doc["asset"]["version"] == "2.0"

    assert len(doc["buffers"]) == 1 and "uri" not in doc["buffers"][0]
    buf_len = doc["buffers"][0]["byteLength"]
    assert buf_len > 0
    assert buf_len <= len(bin_chunk) <= buf_len + 3, "BIN chunk is buffer bytes + at most 3 zero pad bytes"
    assert set(bin_chunk[buf_len:]) <= {0}, "BIN chunk padding must be zeros"
    info = {
        "magic": magic,
        "version": version,
        "total": total,
        "json_chunk_bytes": 8 + len(json_chunk),
        "bin_chunk_bytes": 8 + len(bin_chunk),
        "json_raw_bytes": len(stripped),
        "json_pad": json_pad,
        "bin_raw_bytes": buf_len,
        "bin_pad": len(bin_chunk) - buf_len,
        "json_text": text,
    }
    return doc, bytes(bin_chunk[:buf_len]), info


def read_accessor(doc: dict, buf: bytes, index: int) -> np.ndarray:
    """按 glTF 规则解码一个 accessor，并校验 bufferView/对齐/边界。"""
    acc = doc["accessors"][index]
    bv = doc["bufferViews"][acc["bufferView"]]
    assert bv["buffer"] == 0
    ctype = acc["componentType"]
    dtype = _CTYPE_DTYPES[ctype]
    csize = _CTYPE_SIZES[ctype]
    comps = _TYPE_COMPS[acc["type"]]
    count = acc["count"]
    assert count >= 1
    bv_off = bv["byteOffset"]
    acc_off = acc.get("byteOffset", 0)
    assert bv_off % csize == 0, "bufferView offset must be aligned to component size"
    assert acc_off % csize == 0, "accessor offset must be aligned to component size"
    assert bv_off + bv["byteLength"] <= len(buf)
    start = bv_off + acc_off
    nbytes = count * comps * csize
    assert start + nbytes <= bv_off + bv["byteLength"], "accessor must fit inside its bufferView"
    stride = bv.get("byteStride")
    if stride is not None:
        assert stride % 4 == 0 and 4 <= stride <= 252
        assert stride == comps * csize, "exporter writes tightly packed data"
    flat = np.frombuffer(buf, dtype=dtype, count=count * comps, offset=start)
    if comps == 1:
        return flat.copy()
    return flat.reshape(count, comps).copy()


def validate_gltf(doc: dict, buf: bytes) -> dict:
    """独立结构校验 + 几何一致性校验；返回解码后的几何。"""
    assert doc["scene"] == 0 and 0 <= doc["scene"] < len(doc["scenes"])
    scene_nodes = doc["scenes"][0]["nodes"]
    assert len(scene_nodes) >= 1
    for n in scene_nodes:
        assert 0 <= n < len(doc["nodes"])
    node = doc["nodes"][scene_nodes[0]]
    assert isinstance(node.get("name"), str) and node["name"]
    assert 0 <= node["mesh"] < len(doc["meshes"])
    mesh = doc["meshes"][node["mesh"]]
    assert len(mesh["primitives"]) == 1
    prim = mesh["primitives"][0]
    assert prim.get("mode", 4) == 4, "primitive must be TRIANGLES"
    assert set(prim["attributes"]) == {"POSITION", "NORMAL"}
    assert 0 <= prim["material"] < len(doc["materials"])
    assert len(doc["accessors"]) == 3 and len(doc["bufferViews"]) == 3
    assert len(doc["buffers"]) == 1

    # bufferView 都在 buffer 内且两两不重叠；顶点属性 target=ARRAY_BUFFER，索引 target=ELEMENT_ARRAY_BUFFER
    spans = []
    for bv in doc["bufferViews"]:
        assert bv["buffer"] == 0
        assert bv["byteLength"] > 0
        assert bv["byteOffset"] + bv["byteLength"] <= len(buf)
        spans.append((bv["byteOffset"], bv["byteOffset"] + bv["byteLength"]))
    spans_sorted = sorted(spans)
    for (_, end), (start, _) in zip(spans_sorted, spans_sorted[1:]):
        assert end <= start, "bufferViews must not overlap"
    assert doc["bufferViews"][prim["attributes"]["POSITION"]]["target"] == 34962
    assert doc["bufferViews"][prim["attributes"]["NORMAL"]]["target"] == 34962
    assert doc["bufferViews"][prim["indices"]]["target"] == 34963

    pos = read_accessor(doc, buf, prim["attributes"]["POSITION"])
    nrm = read_accessor(doc, buf, prim["attributes"]["NORMAL"])
    idx = read_accessor(doc, buf, prim["indices"])
    assert pos.dtype == np.float32 and nrm.dtype == np.float32
    assert pos.ndim == 2 and pos.shape[1] == 3 and nrm.shape == pos.shape
    assert np.isfinite(pos).all() and np.isfinite(nrm).all()
    assert idx.dtype in (np.uint16, np.uint32)
    assert doc["accessors"][prim["attributes"]["POSITION"]]["componentType"] == COMPONENT_FLOAT
    # ≤65535 顶点必须 UNSIGNED_SHORT，超过必须 UNSIGNED_INT
    expected_ctype = COMPONENT_UNSIGNED_SHORT if pos.shape[0] <= 65535 else COMPONENT_UNSIGNED_INT
    assert doc["accessors"][prim["indices"]]["componentType"] == expected_ctype

    # POSITION accessor min/max 必须与实际 float32 数据精确相等
    p_acc = doc["accessors"][prim["attributes"]["POSITION"]]
    assert "min" in p_acc and "max" in p_acc
    assert [float(x) for x in pos.min(axis=0)] == p_acc["min"]
    assert [float(x) for x in pos.max(axis=0)] == p_acc["max"]

    # 索引不越界、数量为 3 的倍数、非空
    assert idx.size > 0 and idx.size % 3 == 0
    assert int(idx.min()) >= 0 and int(idx.max()) < pos.shape[0]

    # 法线单位长度
    lens = np.linalg.norm(nrm.astype(np.float64), axis=1)
    assert np.allclose(lens, 1.0, atol=1e-4)

    tri = idx.astype(np.int64).reshape(-1, 3)
    p64 = pos.astype(np.float64)
    a, b, c = p64[tri[:, 0]], p64[tri[:, 1]], p64[tri[:, 2]]
    cross = np.cross(b - a, c - a)
    area2 = np.linalg.norm(cross, axis=1)
    assert (area2 > 0).all(), "exported GLB must not contain degenerate triangles"
    face_n = cross / area2[:, None]
    # 平面着色：三个顶点法线都等于三角面几何法线（硬边保留）；
    # 法线由导出端 float64 毫米坐标算得，这里从 float32 米制坐标重算 → 容差 1e-4（实测 ≤2e-5）
    vert_n = nrm.astype(np.float64)[tri]  # (T, 3, 3)
    assert np.allclose(vert_n, face_n[:, None, :], atol=1e-4)
    assert float(np.abs(vert_n - face_n[:, None, :]).max()) <= 2e-4

    mat = doc["materials"][prim["material"]]
    pbr = mat["pbrMetallicRoughness"]
    assert len(pbr["baseColorFactor"]) == 4 and pbr["baseColorFactor"][3] == 1.0
    for ch in pbr["baseColorFactor"][:3]:
        assert 0.0 <= ch <= 1.0
    assert 0.0 <= pbr["metallicFactor"] <= 1.0 and pbr["metallicFactor"] in (0.0, 1.0)
    assert 0.0 <= pbr["roughnessFactor"] <= 1.0
    return {"pos": pos, "nrm": nrm, "idx": idx, "tri": tri, "face_n": face_n, "area2": area2, "pbr": pbr, "material": mat}


def signed_volume_mm3(geom: dict, unit_scale: float) -> float:
    """三角网格有向体积（mm³）：divergence theorem，V = Σ a·(b×c)/6（输出单位³ ÷ scale³）。"""
    p = geom["pos"].astype(np.float64) / unit_scale
    tri = geom["tri"]
    a, b, c = p[tri[:, 0]], p[tri[:, 1]], p[tri[:, 2]]
    return float(np.einsum("ij,ij->i", a, np.cross(b, c)).sum() / 6.0)


def surface_area_mm2(geom: dict, unit_scale: float) -> float:
    return float(geom["area2"].sum() / 2.0 / (unit_scale**2))


# --------------------------------------------------------------------------- #
# 公共小夹具
# --------------------------------------------------------------------------- #
CUBE_V = [
    [0.0, 0.0, 0.0],
    [10.0, 0.0, 0.0],
    [10.0, 20.0, 0.0],
    [0.0, 20.0, 0.0],
    [0.0, 0.0, 30.0],
    [10.0, 0.0, 30.0],
    [10.0, 20.0, 30.0],
    [0.0, 20.0, 30.0],
]
# 外法线朝外的 12 个三角形（右手定则）
CUBE_F = [
    [0, 2, 1],
    [0, 3, 2],
    [4, 5, 6],
    [4, 6, 7],
    [0, 1, 5],
    [0, 5, 4],
    [3, 7, 6],
    [2, 3, 6],
    [0, 4, 7],
    [0, 7, 3],
    [1, 2, 6],
    [1, 6, 5],
]
CUBE_SIZE_MM = [10.0, 20.0, 30.0]
CUBE_VOLUME_MM3 = 10.0 * 20.0 * 30.0
CUBE_AREA_MM2 = 2 * (10 * 20 + 10 * 30 + 20 * 30)

ANALYTIC_BBOX_MM = {"P01": [100.0, 60.0, 8.0], "P02": [80.0, 50.0, 60.0], "P03": [120.0, 120.0, 12.0]}
PART_MATERIALS = {"P01": "aluminum_6061", "P02": "steel_304", "P03": "brass_c360"}


@pytest.fixture(scope="module")
def plate_files(tmp_path_factory):
    """真实 40×30×10 mm 平板 STEP / STL（体积 12000 mm³，12 三角面）。"""
    d = tmp_path_factory.mktemp("glb-plate")
    step = d / "plate_40x30x10.step"
    stl = d / "plate_40x30x10.stl"
    assert bd.export_step(bd.Box(40, 30, 10), str(step))
    assert bd.export_stl(bd.Box(40, 30, 10), str(stl))
    return {"dir": d, "step": str(step), "stl": str(stl)}


def _export_cube(**kwargs):
    kw = dict(material="aluminum_6061")
    kw.update(kwargs)
    return export_glb_from_mesh(CUBE_V, CUBE_F, **kw)


def _metadata_of(raw: bytes) -> tuple[dict, bytes, dict]:
    return parse_glb(raw)


# --------------------------------------------------------------------------- #
# 1) GLB 容器二进制布局（magic / version / length / chunk / 4 字节对齐）
# --------------------------------------------------------------------------- #
def test_glb_container_header_chunks_and_alignment():
    res = _export_cube(name="cube")
    for raw in (res.glb,):
        doc, buf, info = _metadata_of(raw)
        assert info["magic"] == 0x46546C67
        assert info["version"] == 2
        assert info["total"] == len(raw) == res.metadata["glb"]["bytes"]
        assert info["json_chunk_bytes"] % 4 == 0
        assert info["bin_chunk_bytes"] % 4 == 0
        assert info["json_chunk_bytes"] == res.metadata["glb"]["json_chunk_bytes"]
        assert info["bin_chunk_bytes"] == res.metadata["glb"]["bin_chunk_bytes"]
        assert info["json_raw_bytes"] == res.metadata["glb"]["json_raw_bytes"]
        assert info["json_pad"] == res.metadata["glb"]["json_padding_bytes"]
        assert info["bin_raw_bytes"] == res.metadata["glb"]["bin_raw_bytes"]
        assert info["bin_pad"] == res.metadata["glb"]["bin_padding_bytes"]
        assert 0 <= info["json_pad"] <= 3 and 0 <= info["bin_pad"] <= 3
        # 总长 = 12 头 + (8 + JSON) + (8 + BIN)
        assert len(raw) == 12 + info["json_chunk_bytes"] + info["bin_chunk_bytes"]
        # BIN 未补齐长度 == buffers[0].byteLength == 24*V + 3*T*index_size
        geom = validate_gltf(doc, buf)
        v_count = geom["pos"].shape[0]
        t_count = geom["tri"].shape[0]
        assert info["bin_raw_bytes"] == v_count * 12 * 2 + t_count * 3 * _CTYPE_SIZES[doc["accessors"][2]["componentType"]]
        assert res.metadata["glb"]["sha256"] == hashlib.sha256(raw).hexdigest()

    # 完全相同的输入两次导出 → 字节级确定（确定性）
    again = _export_cube(name="cube")
    assert again.glb == res.glb
    assert again.metadata["glb"]["sha256"] == res.metadata["glb"]["sha256"]


def test_glb_accessor_and_bufferlayout_exact():
    res = _export_cube(name="cube")
    doc, buf, _info = parse_glb(res.glb)
    geom = validate_gltf(doc, buf)
    v_count = geom["pos"].shape[0]
    t_count = geom["tri"].shape[0]
    assert v_count == 24 and t_count == 12  # 8 角 × 3 个面法线；12 个三角形

    pos_acc, nrm_acc, idx_acc = doc["accessors"]
    assert pos_acc["count"] == nrm_acc["count"] == v_count and pos_acc["type"] == "VEC3"
    assert idx_acc["count"] == 3 * t_count and idx_acc["type"] == "SCALAR"
    assert idx_acc["componentType"] == COMPONENT_UNSIGNED_SHORT  # 24 顶点 → uint16

    bv_pos, bv_nrm, bv_idx = doc["bufferViews"]
    assert bv_pos["byteOffset"] == 0 and bv_pos["byteLength"] == v_count * 12
    assert bv_nrm["byteOffset"] == v_count * 12 and bv_nrm["byteLength"] == v_count * 12
    assert bv_idx["byteOffset"] == v_count * 24 and bv_idx["byteLength"] == 3 * t_count * 2
    assert bv_pos["byteOffset"] % 4 == 0 and bv_nrm["byteOffset"] % 4 == 0 and bv_idx["byteOffset"] % 4 == 0
    assert buf[:12] == geom["pos"][0].astype("<f4").tobytes()  # 第一顶点 POSITION 在最前
    # 索引不越界且 24 个（位置,法线）去重顶点全部被引用（每个平坦面 2 个三角形共享 4 个角顶点）
    idx = geom["idx"].astype(np.int64)
    assert idx.max() < v_count and idx.min() >= 0
    assert set(idx.tolist()) == set(range(v_count))
    assert idx.size == 3 * t_count == 36

    # 元数据摘要与解析器实测一致
    meta = res.metadata
    assert meta["mesh"]["vertices"] == v_count and meta["mesh"]["triangles"] == t_count
    assert meta["mesh"]["index_count"] == len(idx)
    assert meta["mesh"]["index_component_type"] == COMPONENT_UNSIGNED_SHORT
    assert meta["mesh"]["degenerate_triangles_dropped"] == 0
    assert meta["mesh"]["name"] == "cube"
    assert doc["asset"]["generator"].startswith("AI Design Studio")
    assert "glTF 2.0" in doc["asset"]["extras"]["format"]


# --------------------------------------------------------------------------- #
# 2) 几何保真：包围盒 / 表面积 / 体积 / 尺寸换算
# --------------------------------------------------------------------------- #
def test_glb_geometry_matches_source_cube():
    res = _export_cube(name="cube")
    doc, buf, _ = parse_glb(res.glb)
    geom = validate_gltf(doc, buf)

    # 默认 mm → m：实际 float32 顶点包围盒 = 源尺寸 × 0.001
    pos = geom["pos"].astype(np.float64)
    size_m = pos.max(axis=0) - pos.min(axis=0)
    assert np.allclose(size_m, np.array(CUBE_SIZE_MM) * DEFAULT_UNIT_SCALE, atol=1e-6)
    # 反算回 mm 的包围盒误差 ≤ 0.1 mm（实测 ~1e-6 mm）
    size_back_mm = size_m / DEFAULT_UNIT_SCALE
    assert np.abs(size_back_mm - np.array(CUBE_SIZE_MM)).max() <= 0.1
    assert res.metadata["bbox_source_mm"]["size"] == pytest.approx(CUBE_SIZE_MM, abs=1e-9)
    assert res.metadata["bbox_source_mm"]["min"] == pytest.approx([0.0, 0.0, 0.0], abs=1e-9)
    assert res.metadata["bbox_gltf"]["min"] == pytest.approx(list(pos.min(axis=0)), abs=0.0)
    assert res.metadata["bbox_gltf"]["max"] == pytest.approx(list(pos.max(axis=0)), abs=0.0)

    # 所有顶点都是源立方体的角点（换算回 mm）
    corners = {(x, y, z) for x in (0.0, 10.0) for y in (0.0, 20.0) for z in (0.0, 30.0)}
    for p in pos / DEFAULT_UNIT_SCALE:
        assert min(math.dist(p, c) for c in corners) <= 1e-4

    # 表面积 / 有向体积与解析值一致
    assert surface_area_mm2(geom, DEFAULT_UNIT_SCALE) == pytest.approx(CUBE_AREA_MM2, rel=1e-5)
    assert signed_volume_mm3(geom, DEFAULT_UNIT_SCALE) == pytest.approx(CUBE_VOLUME_MM3, rel=1e-5)


def test_glb_large_mesh_switches_to_uint32_indices():
    # 129×129 随机起伏网格：33282 个三角形、>65535 个（位置,法线）唯一顶点 → UNSIGNED_INT
    n = 130
    xs, ys = np.meshgrid(np.arange(n, dtype=float), np.arange(n, dtype=float))
    zs = np.random.default_rng(0).random((n, n))
    verts = np.stack([xs.ravel(), ys.ravel(), zs.ravel()], axis=1)
    faces = []
    for i in range(n - 1):
        for j in range(n - 1):
            a = i * n + j
            b, c, d = a + 1, a + n, a + n + 1
            faces.append([a, b, d])
            faces.append([a, d, c])
    res = export_glb_from_mesh(verts, np.array(faces), name="big", material="pla_matte")
    doc, buf, _ = parse_glb(res.glb)
    geom = validate_gltf(doc, buf[:])
    v_count = geom["pos"].shape[0]
    assert v_count > 65535
    assert doc["accessors"][2]["componentType"] == COMPONENT_UNSIGNED_INT
    assert res.metadata["mesh"]["index_component_type"] == COMPONENT_UNSIGNED_INT
    assert geom["tri"].shape[0] == res.metadata["mesh"]["triangles"] == 2 * (n - 1) ** 2
    idx = geom["idx"]
    assert idx.dtype == np.uint32 and int(idx.max()) < v_count
    # 二进制大小与布局严丝合缝：24*V + 3*T*4（+ 至多 3 字节补齐）
    assert res.metadata["glb"]["bin_raw_bytes"] == v_count * 24 + 3 * geom["tri"].shape[0] * 4


def test_degenerate_triangles_dropped_and_counted_honestly():
    # 12 个有效立方体面 + 4 个退化面（3 个重复索引 + 1 个共线零面积）
    verts = [list(v) for v in CUBE_V] + [[0.0, 4.0, 0.0], [5.0, 5.0, 40.0]]
    faces = [list(f) for f in CUBE_F] + [
        [0, 0, 1],  # 重复索引
        [0, 3, 0],  # 重复索引
        [0, 8, 3],  # 共线 (0,0,0)-(0,4,0)-(0,20,0) → 零面积
        [4, 5, 4],  # 重复索引
    ]
    res = export_glb_from_mesh(verts, faces, name="mixed")
    doc, buf, _ = parse_glb(res.glb)
    geom = validate_gltf(doc, buf)
    assert geom["tri"].shape[0] == 12 == res.metadata["mesh"]["triangles"]
    assert res.metadata["mesh"]["degenerate_triangles_dropped"] == 4
    assert res.metadata["mesh"]["source_triangles"] == 16
    assert res.metadata["mesh"]["vertices"] == 24  # 未被引用的多余顶点不写入 GLB
    assert doc["asset"]["extras"]["geometry"]["degenerate_triangles_dropped"] == 4
    assert signed_volume_mm3(geom, DEFAULT_UNIT_SCALE) == pytest.approx(CUBE_VOLUME_MM3, rel=1e-5)


# --------------------------------------------------------------------------- #
# 3) 单位缩放 / 轴向 / 元数据
# --------------------------------------------------------------------------- #
def test_glb_unit_scale_options_and_metadata():
    # 默认 unit_scale=0.001 → m
    res = _export_cube(name="cube")
    extras = parse_glb(res.glb)[0]["asset"]["extras"]
    assert extras["units"]["source"] == "mm"
    assert extras["units"]["encoding"] == "m"
    assert extras["units"]["unit_scale"] == 0.001
    assert extras["bbox_source_mm"]["size"] == pytest.approx(CUBE_SIZE_MM, abs=1e-9)
    assert res.metadata["units"]["encoding"] == "m"

    # unit_scale=1.0 → 保留 mm
    res_mm = _export_cube(name="cube", unit_scale=1.0)
    doc_mm, buf_mm, _ = parse_glb(res_mm.glb)
    geom_mm = validate_gltf(doc_mm, buf_mm)
    assert np.allclose(geom_mm["pos"].max(axis=0) - geom_mm["pos"].min(axis=0), CUBE_SIZE_MM, atol=1e-4)
    ex_mm = doc_mm["asset"]["extras"]
    assert ex_mm["units"]["encoding"] == "mm" and ex_mm["units"]["unit_scale"] == 1.0
    assert ex_mm["bbox_gltf"]["size"] == pytest.approx(CUBE_SIZE_MM, abs=1e-4)
    assert ex_mm["bbox_source_mm"]["size"] == pytest.approx(CUBE_SIZE_MM, abs=1e-9)

    # 自定义缩放 0.01 → custom，尺寸 = 源 × 0.01
    res_c = _export_cube(name="cube", unit_scale=0.01)
    ex_c = parse_glb(res_c.glb)[0]["asset"]["extras"]
    assert ex_c["units"]["encoding"] == "custom" and ex_c["units"]["unit_scale"] == 0.01
    assert ex_c["bbox_gltf"]["size"] == pytest.approx([x * 0.01 for x in CUBE_SIZE_MM], rel=1e-6)
    assert res_c.metadata["units"]["encoding"] == "custom"

    # 内存网格来源没有文件名/路径可泄漏
    assert res.metadata["source"] == {"format": "mesh", "basename": None, "bytes": None, "sha256": None}
    assert "/" not in json.dumps(res.metadata["source"], ensure_ascii=False)


def test_glb_up_axis_y_rotation_and_bbox():
    src_bbox = {"min": [0.0, 0.0, 0.0], "max": [10.0, 20.0, 30.0]}
    res = _export_cube(name="cube", up_axis="Y", unit_scale=1.0)
    doc, buf, _ = parse_glb(res.glb)
    geom = validate_gltf(doc, buf)
    pos = geom["pos"].astype(np.float64)
    # (x, y, z) -> (x, z, -y)：X 不变；Y = 源 Z ∈ [0, 30]；Z = -源 Y ∈ [-20, 0]
    assert pos.min(axis=0) == pytest.approx([0.0, 0.0, -20.0], abs=1e-4)
    assert pos.max(axis=0) == pytest.approx([10.0, 30.0, 0.0], abs=1e-4)
    ex = doc["asset"]["extras"]
    assert ex["axes"]["up_axis"] == "Y" and "Y-up" in ex["axes"]["encoding"]
    assert ex["bbox_source_mm"]["min"] == [0.0, 0.0, 0.0]
    assert ex["bbox_source_mm"]["max"] == [10.0, 20.0, 30.0]
    assert ex["bbox_source_mm"]["size"] == [10.0, 20.0, 30.0]
    assert ex["bbox_gltf"]["min"] == pytest.approx([0.0, 0.0, -20.0], abs=1e-5)
    assert ex["bbox_gltf"]["max"] == pytest.approx([10.0, 30.0, 0.0], abs=1e-5)
    # 纯旋转保持体积与表面积（det=+1）
    assert signed_volume_mm3(geom, 1.0) == pytest.approx(CUBE_VOLUME_MM3, rel=1e-5)
    assert surface_area_mm2(geom, 1.0) == pytest.approx(CUBE_AREA_MM2, rel=1e-5)
    # 源包围盒仍是 CAD 帧下的原值
    assert res.metadata["bbox_source_mm"]["size"] == pytest.approx(CUBE_SIZE_MM, abs=1e-9)

    res_z = _export_cube(name="cube", up_axis="Z", unit_scale=1.0)
    ex_z = parse_glb(res_z.glb)[0]["asset"]["extras"]
    assert ex_z["axes"]["up_axis"] == "Z" and "unchanged" in ex_z["axes"]["encoding"]
    assert ex_z["bbox_gltf"]["size"] == pytest.approx(CUBE_SIZE_MM, abs=1e-4)

    for bad in ("X", "y-up", "", "sideways", "Q"):
        with pytest.raises(GlbExportError) as ei:
            _export_cube(up_axis=bad)
        assert ei.value.code == "INVALID_PARAMETER"


def test_glb_invalid_unit_scale_rejected():
    for bad in (0, 0.0, -0.001, -1, float("nan"), float("inf"), float("-inf"), 1e12, True, "0.001"):
        with pytest.raises(GlbExportError) as ei:
            _export_cube(unit_scale=bad)
        assert ei.value.code == "INVALID_PARAMETER", bad


# --------------------------------------------------------------------------- #
# 4) 材质预设：PBR metallicRoughness
# --------------------------------------------------------------------------- #
def test_material_presets_cover_required_materials_with_real_reference_values():
    required = {"aluminum_6061", "steel_304", "steel_q235", "brass_c360", "titanium_gr5", "pla_matte"}
    assert required <= set(MATERIAL_PRESETS)
    assert set(MATERIAL_PRESETS) == required  # 无未声明预设

    # 参考 F0（线性，来自公开 PBR 参考表——固定在此防止漂移）
    assert MATERIAL_PRESETS["aluminum_6061"].base_color_linear == pytest.approx((0.913, 0.921, 0.925), abs=1e-9)
    assert MATERIAL_PRESETS["steel_304"].base_color_linear == pytest.approx((0.669, 0.639, 0.598), abs=1e-9)
    assert MATERIAL_PRESETS["brass_c360"].base_color_linear == pytest.approx((0.910, 0.778, 0.423), abs=1e-9)
    assert MATERIAL_PRESETS["titanium_gr5"].base_color_linear == pytest.approx((0.542, 0.497, 0.449), abs=1e-9)
    assert MATERIAL_PRESETS["steel_q235"].base_color_linear == pytest.approx((0.560, 0.570, 0.580), abs=1e-9)

    for pid, preset in MATERIAL_PRESETS.items():
        assert preset.id == pid and preset.label and preset.reference and preset.note
        assert preset.metallic in (0.0, 1.0)
        assert 0.0 <= preset.roughness <= 1.0
        lo, hi = preset.roughness_typical_range
        assert 0.0 <= lo <= preset.roughness <= hi <= 1.0
        assert all(0.0 <= c <= 1.0 for c in preset.base_color_linear)
        # sRGB 8-bit 由线性 F0 换算而来，二者自洽
        r8, g8, b8 = preset.base_color_srgb_8bit
        back = [srgb_to_linear(v / 255.0) for v in (r8, g8, b8)]
        assert back == pytest.approx(list(preset.base_color_linear), abs=0.01)
        # 8-bit 量化误差 ≤ 1/255（sRGB 低端斜率 12.92，取 0.01 容差）
        assert [linear_to_srgb(c) for c in preset.base_color_linear] == pytest.approx([v / 255.0 for v in (r8, g8, b8)], abs=0.01)

    # 金属 metallic=1.0；PLA 非金属 metallic=0.0（glTF 缺省为 1.0，必须显式写 0）
    for metal in ("aluminum_6061", "steel_304", "steel_q235", "brass_c360", "titanium_gr5"):
        assert MATERIAL_PRESETS[metal].metallic == 1.0
        assert MATERIAL_PRESETS[metal].material_library_id in {
            "aluminum_6061_t6",
            "steel_304",
            "steel_q235",
            "brass_c360",
            "titanium_gr5",
        }
    pla = MATERIAL_PRESETS["pla_matte"]
    assert pla.metallic == 0.0 and pla.roughness >= 0.8 and pla.material_library_id == "pla"

    # sRGB <-> linear 公式自检（IEC 61966-2-1 关键点）
    assert srgb_to_linear(0.0) == 0.0 and srgb_to_linear(1.0) == pytest.approx(1.0)
    assert srgb_to_linear(0.5) == pytest.approx(0.21404114, abs=1e-6)
    assert linear_to_srgb(0.5) == pytest.approx(0.73535698, abs=1e-6)
    assert linear_to_srgb(srgb_to_linear(0.37)) == pytest.approx(0.37, abs=1e-9)

    # 别名解析（兼容 ais.engineering.materials 的 id）
    assert resolve_material(None).id == "aluminum_6061"
    assert resolve_material("STEEL_304").id == "steel_304"
    assert resolve_material("aluminum_6061_t6").id == "aluminum_6061"
    assert resolve_material("aluminum").id == "aluminum_6061"
    assert resolve_material("brass").id == "brass_c360"
    assert resolve_material("titanium").id == "titanium_gr5"
    assert resolve_material("pla").id == "pla_matte"
    for bad in ("unobtainium", "gold", "", "   "):
        with pytest.raises(GlbExportError) as ei:
            resolve_material(bad)
        assert ei.value.code == "UNKNOWN_MATERIAL"


def test_glb_material_pbr_preset_embedded_in_every_preset():
    for pid, preset in MATERIAL_PRESETS.items():
        res = _export_cube(name="cube", material=pid)
        doc, buf, _ = parse_glb(res.glb)
        geom = validate_gltf(doc, buf)
        assert len(doc["materials"]) == 1
        mat = geom["material"]
        pbr = geom["pbr"]
        assert mat["name"] == pid
        assert mat["doubleSided"] is False
        # baseColorFactor 是线性 RGB + alpha 1.0
        assert pbr["baseColorFactor"] == pytest.approx([*preset.base_color_linear, 1.0], abs=0.0)
        assert pbr["metallicFactor"] == preset.metallic
        assert pbr["roughnessFactor"] == preset.roughness
        assert "baseColorTexture" not in pbr and "metallicRoughnessTexture" not in pbr
        # asset.extras 与 material.extras 都写明预设与来源
        ex_mat = doc["asset"]["extras"]["material"]
        assert ex_mat["preset"] == pid and ex_mat["reference"] == preset.reference
        assert mat["extras"]["material_library_id"] == preset.material_library_id
        assert mat["extras"]["base_color_srgb_8bit"] == list(preset.base_color_srgb_8bit)
        assert res.metadata["material"]["preset"] == pid
        assert res.metadata["material"]["metallic"] == preset.metallic
        assert res.metadata["material"]["roughness"] == preset.roughness

    # 别名导出也落到规范预设 id
    res_alias = _export_cube(material="aluminum_6061_t6")
    assert res_alias.metadata["material"]["preset"] == "aluminum_6061"
    with pytest.raises(GlbExportError) as ei:
        _export_cube(material="unobtainium")
    assert ei.value.code == "UNKNOWN_MATERIAL"
    assert "available" in ei.value.details


# --------------------------------------------------------------------------- #
# 5) 真实 P01 / P02 / P03 STEP 导出
# --------------------------------------------------------------------------- #
def test_p01_p02_p03_step_export_real_geometry(part_runs):
    for name in ("P01", "P02", "P03"):
        run = part_runs[name]
        step = run.build["step_path"]
        expected_mm = np.array(ANALYTIC_BBOX_MM[name])
        assert run.measurement["bbox_size"] == pytest.approx(list(expected_mm), abs=1e-3)

        res = export_glb(step, material=PART_MATERIALS[name], name=name)
        doc, buf, info = parse_glb(res.glb)
        geom = validate_gltf(doc, buf)

        # 三角面数 > 0；顶点索引不越界（validate_gltf 已断言 0 <= idx < V）；无退化面
        tri_count = geom["tri"].shape[0]
        assert tri_count > 100, (name, tri_count)
        assert res.metadata["mesh"]["triangles"] == tri_count
        assert res.metadata["mesh"]["vertices"] == geom["pos"].shape[0]
        assert res.metadata["mesh"]["source_triangles"] == tri_count
        assert res.metadata["mesh"]["degenerate_triangles_dropped"] == 0

        # 包围盒与源几何误差 ≤ 0.1 mm（按 unit_scale 换算回 mm）；同时与 B-rep 实测一致
        unit_scale = DEFAULT_UNIT_SCALE
        size_gltf = geom["pos"].max(axis=0) - geom["pos"].min(axis=0)
        size_mm = size_gltf.astype(np.float64) / unit_scale
        err = np.abs(size_mm - expected_mm)
        assert float(err.max()) <= 0.1, (name, size_mm.tolist(), err.tolist())
        assert size_mm == pytest.approx(list(expected_mm), abs=0.1)
        assert res.metadata["bbox_source_mm"]["size"] == pytest.approx(list(expected_mm), abs=0.1)
        assert res.metadata["bbox_gltf"]["size"] == pytest.approx(list(size_gltf), abs=0.0)
        # 与 B-rep 实测包围盒（run.measurement）误差同样 ≤ 0.1 mm
        assert np.abs(size_mm - np.array(run.measurement["bbox_size"])).max() <= 0.1
        # 源包围盒 min 与 B-rep 实测 min 一致（≤ 0.1 mm）
        assert np.abs(np.array(res.metadata["bbox_source_mm"]["min"]) - np.array(run.measurement["bbox_min"])).max() <= 0.1

        # 有向体积与 B-rep 实测体积（mm³）吻合（三角化内接曲面 → 容许 2% 偏差，实测 < 0.1%）
        vol = signed_volume_mm3(geom, unit_scale)
        assert vol > 0, "outward winding expected (positive signed volume)"
        assert vol == pytest.approx(run.measurement["volume"], rel=0.02)

        # 元数据：源文件 sha256 / 格式 / 三角化容差 / 单位 / 路径不泄漏
        src_path = os.path.abspath(step)
        assert res.metadata["source"]["format"] == "step"
        assert res.metadata["source"]["basename"] == "part.step"
        assert res.metadata["source"]["sha256"] == hashlib.sha256(Path(step).read_bytes()).hexdigest()
        tess = res.metadata["tessellation"]
        assert tess["linear_tolerance_mm"] == DEFAULT_LINEAR_TOLERANCE_MM == 0.05
        assert tess["angular_tolerance_rad"] == DEFAULT_ANGULAR_TOLERANCE_RAD == 0.15
        ex = doc["asset"]["extras"]
        assert ex["tessellation"] == tess
        assert ex["units"]["source"] == "mm" and ex["units"]["encoding"] == "m" and ex["units"]["unit_scale"] == 0.001
        assert ex["source"]["basename"] == "part.step"
        assert ex["material"]["preset"] == PART_MATERIALS[name]
        assert ex["geometry"]["triangles"] == tri_count and ex["geometry"]["vertices"] == geom["pos"].shape[0]
        # JSON chunk 与元数据里不出现源文件目录（不泄漏本机路径）
        src_dir = os.path.dirname(src_path)
        assert src_dir not in info["json_text"]
        assert src_dir not in json.dumps(res.metadata, ensure_ascii=False)

        # 确定性：同一 STEP 再导一次字节完全相同
        res2 = export_glb(step, material=PART_MATERIALS[name], name=name)
        assert res2.glb == res.glb


def test_step_export_tolerance_is_honoured(part_runs):
    step = part_runs["P03"].build["step_path"]
    coarse = export_glb_from_step(step, linear_tolerance_mm=0.5, angular_tolerance_rad=0.8)
    fine = export_glb_from_step(step, linear_tolerance_mm=0.01, angular_tolerance_rad=0.08)
    assert fine.metadata["mesh"]["triangles"] > coarse.metadata["mesh"]["triangles"]
    assert fine.metadata["tessellation"]["angular_tolerance_rad"] == 0.08
    assert coarse.metadata["tessellation"]["linear_tolerance_mm"] == 0.5
    # 两种容差下都是合法 glTF
    for res in (coarse, fine):
        validate_gltf(*parse_glb(res.glb)[:2])
    # 超范围容差 → 结构化拒绝
    for kw in ({"linear_tolerance_mm": 0.0}, {"linear_tolerance_mm": -1}, {"linear_tolerance_mm": 99}, {"angular_tolerance_rad": 0}, {"angular_tolerance_rad": 3.0}):
        with pytest.raises(GlbExportError) as ei:
            export_glb_from_step(step, **kw)
        assert ei.value.code == "INVALID_PARAMETER"


# --------------------------------------------------------------------------- #
# 6) 真实 STL 导出（与 STEP 导出的 GLB 包围盒互相印证）
# --------------------------------------------------------------------------- #
def test_stl_export_real_p01_p02_p03_matches_step_and_source(part_runs):
    for name in ("P01", "P02", "P03"):
        run = part_runs[name]
        stl = run.build["stl_path"]
        expected_mm = np.array(ANALYTIC_BBOX_MM[name])

        res_stl = export_glb_from_stl(stl, material=PART_MATERIALS[name], name=name)
        doc, buf, info = parse_glb(res_stl.glb)
        geom = validate_gltf(doc, buf)
        tri_count = geom["tri"].shape[0]
        assert tri_count > 100
        assert res_stl.metadata["source"]["format"] == "stl"
        assert res_stl.metadata["source"]["basename"] == "part.stl"
        assert res_stl.metadata["source"]["sha256"] == hashlib.sha256(Path(stl).read_bytes()).hexdigest()
        assert res_stl.metadata["tessellation"] is None
        assert "tessellation" not in doc["asset"]["extras"]

        # 包围盒：沙箱 STL 角容差 0.2 rad → P03 实测误差 0.075 mm，仍在 0.1 mm 门槛内
        size_mm = (geom["pos"].max(axis=0) - geom["pos"].min(axis=0)).astype(np.float64) / DEFAULT_UNIT_SCALE
        assert float(np.abs(size_mm - expected_mm).max()) <= 0.1, (name, size_mm.tolist())
        assert res_stl.metadata["bbox_source_mm"]["size"] == pytest.approx(list(size_mm), abs=0.1)

        # 与同一零件的 STEP-导出 GLB 包围盒差 ≤ 0.1 mm
        res_step = export_glb(run.build["step_path"], material=PART_MATERIALS[name], name=name)
        step_size_mm = np.array(parse_glb(res_step.glb)[0]["asset"]["extras"]["bbox_gltf"]["size"], dtype=np.float64)
        assert np.abs(step_size_mm / DEFAULT_UNIT_SCALE - size_mm).max() <= 0.1

        # 三角数与 STL 实际三角数一致（trimesh 读入后无增删）
        import trimesh

        mesh = trimesh.load(stl, force="mesh")
        assert tri_count == len(mesh.faces)
        assert res_stl.metadata["mesh"]["triangles"] == tri_count
        # 有向体积与 B-rep 体积一致（STL 内接曲面，2% 以内）
        vol = signed_volume_mm3(geom, DEFAULT_UNIT_SCALE)
        assert vol == pytest.approx(run.measurement["volume"], rel=0.02)

        # STL 路径同样确定性
        assert export_glb_from_stl(stl, material=PART_MATERIALS[name], name=name).glb == res_stl.glb


# --------------------------------------------------------------------------- #
# 7) 负例：结构化错误、不产假几何、不泄路径
# --------------------------------------------------------------------------- #
def test_export_errors_structured_and_never_fake_geometry(tmp_path):
    d = tmp_path / "negative"
    d.mkdir()
    (d / "empty.stl").write_bytes(b"")
    (d / "empty.step").write_text("", encoding="utf-8")
    (d / "garbage.stl").write_bytes(b"this is not an stl at all\n" * 3)
    (d / "zero_tri.stl").write_bytes(b"\x00" * 80 + struct.pack("<I", 0))
    (d / "bad.step").write_text("this is not a STEP file\n", encoding="utf-8")
    (d / "model.obj").write_text("v 0 0 0\n", encoding="utf-8")
    (d / "dir.step").mkdir()
    missing = d / "missing.step"

    cases = [
        (missing, "FILE_NOT_FOUND"),
        (d / "dir.step", "FILE_NOT_FOUND"),
        (d / "empty.stl", "EMPTY_FILE"),
        (d / "empty.step", "EMPTY_FILE"),
        (d / "bad.step", "GEOMETRY_LOAD_FAILED"),
        (d / "garbage.stl", "EMPTY_MESH"),
        (d / "zero_tri.stl", "EMPTY_MESH"),
        (d / "model.obj", "UNSUPPORTED_FORMAT"),
    ]
    for path, expected in cases:
        with pytest.raises(GlbExportError) as ei:
            export_glb(path)
        err = ei.value
        assert err.code == expected, (path.name, err.code)
        assert err.message
        # 绝不回显目录路径
        assert str(d) not in err.message and str(tmp_path) not in err.message
        assert err.to_dict()["code"] == expected

    # 显式入口同样拒绝错误类型
    with pytest.raises(GlbExportError) as ei:
        export_glb_from_step(d / "model.obj")
    assert ei.value.code == "GEOMETRY_LOAD_FAILED"
    with pytest.raises(GlbExportError) as ei:
        export_glb_from_stl(missing)
    assert ei.value.code == "FILE_NOT_FOUND"

    # 内存网格负例：越界索引 / NaN / 全退化 / 空面表 / 坏形状
    bad_meshes = [
        ([[0, 0, 0], [1, 0, 0], [0, 1, 0]], [[0, 1, 5]], "INVALID_MESH"),
        ([[0, 0, 0], [1, 0, 0], [0, 1, 0]], [[0, -1, 2]], "INVALID_MESH"),
        ([[0, 0, 0], [1, 0, 0], [0, float("nan"), 0]], [[0, 1, 2]], "INVALID_MESH"),
        ([[0, 0, 0], [1, 0, 0], [0, 0, 0]], [[0, 1, 2]], "EMPTY_MESH"),
        ([[0, 0, 0], [1, 0, 0], [2, 0, 0]], [[0, 1, 2]], "EMPTY_MESH"),  # 共线零面积
        ([[0, 0, 0], [1, 0, 0], [0, 1, 0]], [], "EMPTY_MESH"),
        ([[0, 0, 0], [1, 0, 0], [0, 1, 0]], [[0, 1]], "INVALID_MESH"),  # 坏面形状 (M,2)
    ]
    for verts, faces, expected in bad_meshes:
        with pytest.raises(GlbExportError) as ei:
            export_glb_from_mesh(verts, faces)
        assert ei.value.code == expected

    # 成功路径才有 .glb 字节：失败时结构化对象不含 glb 字段
    err_dict = GlbExportError("EMPTY_MESH", "x").to_dict()
    assert "glb" not in err_dict


def test_write_glb_file_roundtrip(plate_files, tmp_path):
    out = tmp_path / "sub" / "plate.glb"
    res = export_glb_from_step(plate_files["step"], material="steel_304")
    written = write_glb_file(out, plate_files["step"], material="steel_304")
    assert out.is_file() and out.read_bytes() == written.glb == res.glb
    doc, buf, _ = parse_glb(out.read_bytes())
    geom = validate_gltf(doc, buf)
    assert geom["tri"].shape[0] == 12
    assert (geom["pos"].max(axis=0) - geom["pos"].min(axis=0)).astype(np.float64) / DEFAULT_UNIT_SCALE == pytest.approx([40.0, 30.0, 10.0], abs=0.05)
    assert signed_volume_mm3(geom, DEFAULT_UNIT_SCALE) == pytest.approx(12000.0, rel=1e-4)
    with pytest.raises(GlbExportError) as ei:
        write_glb_file(tmp_path / "x.glb", tmp_path / "nope.step")
    assert ei.value.code == "FILE_NOT_FOUND"


# --------------------------------------------------------------------------- #
# 8) HTTP API：POST /api/v2/export/glb
# --------------------------------------------------------------------------- #
def _make_app(tmp_path, roots=None):
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    app = create_app(settings=settings, enable_live_vlm=False)
    if roots is not None:
        app.state.export_allowed_roots = list(roots)
    return app, TestClient(app)


@pytest.fixture()
def api_env(tmp_path, plate_files):
    """应用 + 位于允许根目录内的真实 STEP/STL（40×30×10 mm 平板）。"""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    step = allowed / "plate_40x30x10.step"
    stl = allowed / "plate_40x30x10.stl"
    step.write_bytes(Path(plate_files["step"]).read_bytes())
    stl.write_bytes(Path(plate_files["stl"]).read_bytes())
    app, tc = _make_app(tmp_path, roots=[allowed])
    return {"app": app, "tc": tc, "allowed": allowed, "step": step, "stl": stl, "tmp": tmp_path}


def test_api_export_glb_binary_stream_headers_and_meta(api_env, monkeypatch):
    monkeypatch.delenv("AIS_EXPORT_ALLOWED_ROOTS", raising=False)
    tc = api_env["tc"]
    step = api_env["step"]

    r = tc.post("/api/v2/export/glb", json={"step_path": str(step)})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].split(";")[0] == "model/gltf-binary"
    assert r.headers["content-disposition"] == 'attachment; filename="plate_40x30x10.glb"'
    assert r.headers["x-content-type-options"] == "nosniff"
    raw = r.content
    doc, buf, info = parse_glb(raw)
    geom = validate_gltf(doc, buf)

    # 响应头与字节实测一致
    assert r.headers["x-ais-glb-bytes"] == str(len(raw))
    assert r.headers["x-ais-glb-sha256"] == hashlib.sha256(raw).hexdigest()
    assert r.headers["x-ais-glb-vertices"] == str(geom["pos"].shape[0])
    assert r.headers["x-ais-glb-triangles"] == str(geom["tri"].shape[0]) == "12"
    assert r.headers["x-ais-glb-material"] == "aluminum_6061"
    assert [float(x) for x in r.headers["x-ais-glb-bbox-mm"].split(",")] == pytest.approx([40.0, 30.0, 10.0], abs=0.05)
    # 几何：40×30×10 平板，默认 mm→m，不可见本机目录
    size_mm = (geom["pos"].max(axis=0) - geom["pos"].min(axis=0)).astype(np.float64) / DEFAULT_UNIT_SCALE
    assert np.abs(size_mm - np.array([40.0, 30.0, 10.0])).max() <= 0.1
    assert signed_volume_mm3(geom, DEFAULT_UNIT_SCALE) == pytest.approx(12000.0, rel=1e-4)
    assert str(api_env["allowed"]) not in info["json_text"]
    assert str(api_env["tmp"]) not in info["json_text"]
    assert doc["asset"]["extras"]["source"]["basename"] == "plate_40x30x10.step"

    # 确定性：同请求两次字节相同
    r_again = tc.post("/api/v2/export/glb", json={"step_path": str(step)})
    assert r_again.content == raw

    # 参数透传：material / unit_scale / up_axis
    r_param = tc.post(
        "/api/v2/export/glb?meta=1",
        json={"step_path": str(step), "material": "pla_matte", "unit_scale": 1.0, "up_axis": "Y"},
    )
    assert r_param.status_code == 200, r_param.text
    body = r_param.json()
    assert body["ok"] is True and body["module"] == "glb_export"
    assert body["units"]["encoding"] == "mm" and body["units"]["unit_scale"] == 1.0
    assert body["axes"]["up_axis"] == "Y"
    assert body["material"]["preset"] == "pla_matte" and body["material"]["metallic"] == 0.0
    assert body["mesh"]["triangles"] == 12
    assert body["bbox_source_mm"]["size"] == pytest.approx([40.0, 30.0, 10.0], abs=1e-6)
    assert body["bbox_gltf"]["size"] == pytest.approx([40.0, 10.0, 30.0], abs=1e-4)  # Y-up: (x, z, -y)
    assert body["download"] == {"filename": "plate_40x30x10.glb", "media_type": "model/gltf-binary"}
    assert body["glb"]["bytes"] == body["glb"]["json_chunk_bytes"] + body["glb"]["bin_chunk_bytes"] + 12
    assert body["glb"]["magic_hex"] == "0x46546C67" and body["glb"]["version"] == 2
    # meta 模式不返回 GLB 字节本体
    assert "glb_base64" not in body and all(not isinstance(v, (bytes, bytearray)) for v in body.values())

    # STL 输入
    r_stl = tc.post("/api/v2/export/glb?meta=1", json={"stl_path": str(api_env["stl"])})
    assert r_stl.status_code == 200, r_stl.text
    body_stl = r_stl.json()
    assert body_stl["source"]["format"] == "stl" and body_stl["source"]["basename"] == "plate_40x30x10.stl"
    assert body_stl["mesh"]["triangles"] == 12 and body_stl["tessellation"] is None
    assert body_stl["bbox_source_mm"]["size"] == pytest.approx([40.0, 30.0, 10.0], abs=1e-4)
    r_stl_raw = tc.post("/api/v2/export/glb", json={"stl_path": str(api_env["stl"])})
    assert r_stl_raw.status_code == 200
    assert r_stl_raw.headers["content-type"].split(";")[0] == "model/gltf-binary"
    doc_s, buf_s, _ = parse_glb(r_stl_raw.content)
    assert validate_gltf(doc_s, buf_s)["tri"].shape[0] == 12

    # 显式 STEP 容差生效（更细 → 更多三角面）；沙箱 STL 无需容差
    r_fine = tc.post(
        "/api/v2/export/glb?meta=1",
        json={"step_path": str(step), "linear_tolerance_mm": 0.01, "angular_tolerance_rad": 0.05},
    )
    assert r_fine.status_code == 200 and r_fine.json()["tessellation"]["angular_tolerance_rad"] == 0.05


def test_api_export_glb_project_version_and_controlled_fixture(tmp_path, part_runs, monkeypatch):
    monkeypatch.delenv("AIS_EXPORT_ALLOWED_ROOTS", raising=False)
    app, tc = _make_app(tmp_path, roots=[tmp_path])
    store = app.state.store
    store.create_project("GLB 导出 API 测试", project_id="glb-demo")
    run1 = part_runs["P01"]
    store.save_version(
        "glb-demo",
        1,
        spec=load_spec("P01"),
        script=load_script("P01"),
        artifacts={"step": run1.build["step_path"], "stl": run1.build["stl_path"]},
        measure=run1.measurement,
        checks=run1.checks,
    )
    store.save_version(
        "glb-demo", 2, spec=load_spec("P01"), script=load_script("P01"), artifacts={"stl": run1.build["stl_path"]}
    )
    store.save_version("glb-demo", 3, spec=load_spec("P01"), script=load_script("P01"), artifacts={})

    # v1（有 STEP）→ 真几何 100×60×8 mm
    r1 = tc.post("/api/v2/export/glb", json={"project_id": "glb-demo", "version": 1, "material": "steel_304"})
    assert r1.status_code == 200, r1.text
    assert r1.headers["content-type"].split(";")[0] == "model/gltf-binary"
    assert r1.headers["content-disposition"] == 'attachment; filename="glb-demo_v1_part.glb"'
    doc1, buf1, _ = parse_glb(r1.content)
    g1 = validate_gltf(doc1, buf1)
    size1 = (g1["pos"].max(axis=0) - g1["pos"].min(axis=0)).astype(np.float64) / DEFAULT_UNIT_SCALE
    assert np.abs(size1 - np.array([100.0, 60.0, 8.0])).max() <= 0.1
    assert doc1["asset"]["extras"]["source"]["format"] == "step"
    assert g1["pbr"]["metallicFactor"] == 1.0 and g1["pbr"]["roughnessFactor"] == 0.3

    # v2（只有 STL）→ 自动回退 STL，仍按 mm 口径
    r2 = tc.post("/api/v2/export/glb?meta=1", json={"project_id": "glb-demo", "version": 2})
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["source"]["format"] == "stl" and b2["source"]["basename"] == "part.stl"
    assert b2["bbox_source_mm"]["size"] == pytest.approx([100.0, 60.0, 8.0], abs=0.1)
    assert b2["mesh"]["triangles"] > 100 and b2["download"]["filename"] == "glb-demo_v2_part.glb"

    # 受控夹具名 P01（沙箱真建 STEP → 导出）
    rfx = tc.post("/api/v2/export/glb", json={"fixture": "P01", "material": "brass_c360"})
    assert rfx.status_code == 200, rfx.text
    assert rfx.headers["content-disposition"] == 'attachment; filename="fixture_P01.glb"'
    docf, buff, _ = parse_glb(rfx.content)
    gf = validate_gltf(docf, buff)
    sizef = (gf["pos"].max(axis=0) - gf["pos"].min(axis=0)).astype(np.float64) / DEFAULT_UNIT_SCALE
    assert np.abs(sizef - np.array([100.0, 60.0, 8.0])).max() <= 0.1
    assert docf["asset"]["extras"]["material"]["preset"] == "brass_c360"
    assert docf["asset"]["extras"]["geometry"]["triangles"] == gf["tri"].shape[0] > 100
    assert gf["pbr"]["roughnessFactor"] == 0.25

    # 负例：未知/非法夹具名（白名单 P01..P10，不做路径解析）
    for bad in ("P99", "P00", "P11", "../P01", "p01;rm", "P01/../../etc"):
        rb = tc.post("/api/v2/export/glb", json={"fixture": bad})
        assert rb.status_code == 404 and rb.json()["error"]["code"] == "FIXTURE_NOT_FOUND", bad

    # 负例：项目引用
    r_no_ver = tc.post("/api/v2/export/glb", json={"project_id": "glb-demo"})
    assert r_no_ver.status_code == 422 and r_no_ver.json()["error"]["code"] == "INVALID_PROJECT_REFERENCE"
    r_no_pid = tc.post("/api/v2/export/glb", json={"version": 1})
    assert r_no_pid.status_code == 422 and r_no_pid.json()["error"]["code"] == "INVALID_PROJECT_REFERENCE"
    r_noproj = tc.post("/api/v2/export/glb", json={"project_id": "nope", "version": 1})
    assert r_noproj.status_code == 404 and r_noproj.json()["error"]["code"] == "PROJECT_NOT_FOUND"
    r_nover = tc.post("/api/v2/export/glb", json={"project_id": "glb-demo", "version": 99})
    assert r_nover.status_code == 404 and r_nover.json()["error"]["code"] == "VERSION_NOT_FOUND"
    r_nogeo = tc.post("/api/v2/export/glb", json={"project_id": "glb-demo", "version": 3})
    assert r_nogeo.status_code == 404 and r_nogeo.json()["error"]["code"] == "GEOMETRY_NOT_FOUND"
    r_badid = tc.post("/api/v2/export/glb", json={"project_id": "../evil", "version": 1})
    assert r_badid.status_code == 422 and r_badid.json()["error"]["code"] == "INVALID_PROJECT_REFERENCE"
    # v2 只有 STL，显式给 STEP 容差 → 422（容差只对 STEP 生效）
    r_stl_tol = tc.post("/api/v2/export/glb", json={"project_id": "glb-demo", "version": 2, "linear_tolerance_mm": 0.05})
    assert r_stl_tol.status_code == 422 and r_stl_tol.json()["error"]["code"] == "INVALID_PARAMETER"


def test_api_export_glb_blocks_traversal_and_bad_input(api_env, tmp_path, monkeypatch):
    monkeypatch.delenv("AIS_EXPORT_ALLOWED_ROOTS", raising=False)
    tc = api_env["tc"]
    allowed = api_env["allowed"]
    step = api_env["step"]

    # 允许根目录之外的“秘密”文件（内容仍是合法 STEP → 若被读到就会 200，借此证明真拦截）
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret.step"
    secret.write_bytes(step.read_bytes())

    def assert_error(resp, status, code, *, leak=()):
        assert resp.status_code == status, (resp.status_code, resp.text[:300])
        body = resp.json()
        assert body["ok"] is False and body["error"]["code"] == code
        assert body["error"]["message"]
        text = resp.text
        for token in leak:
            assert token not in text, f"response leaked path token {token!r}"
        assert not resp.headers.get("content-type", "").startswith("model/gltf-binary")

    # 1) 路径穿越 / 非法路径
    assert_error(
        tc.post("/api/v2/export/glb", json={"step_path": str(allowed / ".." / "outside" / "secret.step")}),
        400,
        "PATH_TRAVERSAL_DETECTED",
        leak=(str(outside), str(allowed), "secret.step"),
    )
    assert_error(
        tc.post("/api/v2/export/glb", json={"step_path": "../../etc/secret.step"}),
        400,
        "PATH_TRAVERSAL_DETECTED",
    )
    assert_error(tc.post("/api/v2/export/glb", json={"step_path": "relative/secret.step"}), 400, "INVALID_PATH")
    assert_error(
        tc.post("/api/v2/export/glb", json={"step_path": str(step) + "\n"}),
        400,
        "PATH_TRAVERSAL_DETECTED",
    )
    assert_error(
        tc.post("/api/v2/export/glb", json={"step_path": str(step).replace("plate_", "plate_\x00")}),
        400,
        "PATH_TRAVERSAL_DETECTED",
    )
    assert_error(tc.post("/api/v2/export/glb", json={"step_path": "/etc/passwd"}), 403, "PATH_NOT_ALLOWED")
    assert_error(tc.post("/api/v2/export/glb", json={"stl_path": str(secret)}), 403, "PATH_NOT_ALLOWED")

    # 2) 白名单内符号链接指向白名单外 → 仍被拒（resolve 后判定）
    link = allowed / "link.step"
    link.symlink_to(secret)
    assert_error(tc.post("/api/v2/export/glb", json={"step_path": str(link)}), 403, "PATH_NOT_ALLOWED", leak=(str(outside),))

    # 3) 白名单内但文件问题
    assert_error(
        tc.post("/api/v2/export/glb", json={"step_path": str(allowed / "missing.step")}),
        404,
        "FILE_NOT_FOUND",
        leak=(str(allowed),),
    )
    empty = allowed / "empty.step"
    empty.write_bytes(b"")
    assert_error(tc.post("/api/v2/export/glb", json={"step_path": str(empty)}), 422, "EMPTY_FILE", leak=(str(allowed),))
    corrupt = allowed / "corrupt.step"
    corrupt.write_text("this is not a STEP file\n", encoding="utf-8")
    assert_error(
        tc.post("/api/v2/export/glb", json={"step_path": str(corrupt)}),
        422,
        "GEOMETRY_LOAD_FAILED",
        leak=(str(allowed),),
    )
    garbage_stl = allowed / "garbage.stl"
    garbage_stl.write_bytes(b"not an stl\n" * 3)
    assert_error(tc.post("/api/v2/export/glb", json={"stl_path": str(garbage_stl)}), 422, "EMPTY_MESH")

    # 4) 后缀 / 组合 / 参数校验
    obj = allowed / "model.obj"
    obj.write_text("v 0 0 0\n", encoding="utf-8")
    assert_error(tc.post("/api/v2/export/glb", json={"step_path": str(obj)}), 422, "UNSUPPORTED_FORMAT")
    assert_error(tc.post("/api/v2/export/glb", json={"stl_path": str(step)}), 422, "UNSUPPORTED_FORMAT")
    assert_error(tc.post("/api/v2/export/glb", json={}), 422, "MISSING_GEOMETRY_INPUT")
    assert_error(
        tc.post("/api/v2/export/glb", json={"step_path": str(step), "stl_path": str(api_env["stl"])}),
        422,
        "INVALID_REQUEST",
    )
    assert_error(
        tc.post("/api/v2/export/glb", json={"step_path": str(step), "fixture": "P01"}),
        422,
        "INVALID_REQUEST",
    )
    assert_error(
        tc.post("/api/v2/export/glb", json={"step_path": str(step), "project_id": "glb-demo", "version": 1}),
        422,
        "INVALID_REQUEST",
    )
    assert_error(
        tc.post("/api/v2/export/glb", json={"stl_path": str(api_env["stl"]), "linear_tolerance_mm": 0.05}),
        422,
        "INVALID_PARAMETER",
    )
    assert_error(
        tc.post("/api/v2/export/glb", json={"step_path": str(step), "material": "unobtainium"}),
        422,
        "UNKNOWN_MATERIAL",
    )
    assert_error(tc.post("/api/v2/export/glb", json={"step_path": str(step), "unit_scale": -0.001}), 422, "INVALID_PARAMETER")
    assert_error(tc.post("/api/v2/export/glb", json={"step_path": str(step), "unit_scale": 0}), 422, "INVALID_PARAMETER")
    assert_error(tc.post("/api/v2/export/glb", json={"step_path": str(step), "up_axis": "Q"}), 422, "INVALID_PARAMETER")
    assert_error(
        tc.post("/api/v2/export/glb", json={"step_path": str(step), "linear_tolerance_mm": 99}),
        422,
        "INVALID_PARAMETER",
    )
    assert_error(
        tc.post("/api/v2/export/glb", json={"step_path": str(step), "angular_tolerance_rad": -1}),
        422,
        "INVALID_PARAMETER",
    )

    # 5) 对照：把同一份合法 STEP 放进白名单 → 200（证明前面拒绝是因为白名单/校验，不是文件本身）
    ok_step = allowed / "ok.step"
    ok_step.write_bytes(step.read_bytes())
    r_ok = tc.post("/api/v2/export/glb", json={"step_path": str(ok_step)})
    assert r_ok.status_code == 200
    assert r_ok.headers["x-ais-glb-triangles"] == "12"


def test_api_export_default_roots_data_dir_and_env_whitelist(tmp_path, plate_files, monkeypatch):
    """默认只允许 data_dir；AIS_EXPORT_ALLOWED_ROOTS 可显式白名单目录。"""
    monkeypatch.delenv("AIS_EXPORT_ALLOWED_ROOTS", raising=False)
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    app = create_app(settings=settings, enable_live_vlm=False)
    assert not hasattr(app.state, "export_allowed_roots")
    tc = TestClient(app)

    inside_dir = Path(settings.data_dir) / "models"
    inside_dir.mkdir(parents=True)
    in_step = inside_dir / "in.step"
    in_step.write_bytes(Path(plate_files["step"]).read_bytes())
    out_step = tmp_path / "out.step"
    out_step.write_bytes(Path(plate_files["step"]).read_bytes())

    # 默认根目录 = data_dir：data_dir 内放行，data_dir 外拒绝
    r_in = tc.post("/api/v2/export/glb", json={"step_path": str(in_step)})
    assert r_in.status_code == 200 and r_in.headers["x-ais-glb-triangles"] == "12"
    r_out = tc.post("/api/v2/export/glb", json={"step_path": str(out_step)})
    assert r_out.status_code == 403 and r_out.json()["error"]["code"] == "PATH_NOT_ALLOWED"
    assert str(tmp_path) not in r_out.text

    # 环境变量显式白名单目录 → 放行（不再看 data_dir）
    env_dir = tmp_path / "env_allowed"
    env_dir.mkdir()
    env_step = env_dir / "env.step"
    env_step.write_bytes(Path(plate_files["step"]).read_bytes())
    monkeypatch.setenv("AIS_EXPORT_ALLOWED_ROOTS", os.pathsep.join([str(env_dir), str(tmp_path / "does-not-exist")]))
    r_env = tc.post("/api/v2/export/glb", json={"step_path": str(env_step)})
    assert r_env.status_code == 200 and r_env.headers["x-ais-glb-triangles"] == "12"
    # data_dir / tmp_path 其他位置不在 env 白名单里 → 拒绝
    for path in (in_step, out_step):
        r_env_deny = tc.post("/api/v2/export/glb", json={"step_path": str(path)})
        assert r_env_deny.status_code == 403 and r_env_deny.json()["error"]["code"] == "PATH_NOT_ALLOWED"


def test_api_export_keeps_existing_endpoints_untouched(api_env):
    tc = api_env["tc"]
    assert tc.get("/api/health").status_code == 200
    paths = api_env["app"].openapi().get("paths", {})
    assert "/api/v2/export/glb" in paths and "post" in paths["/api/v2/export/glb"]
    for existing in (
        "/api/v2/assembly/interference",
        "/api/v2/assembly/bom",
        "/api/v2/drawing/svg",
        "/api/v2/engineering/analyze",
        "/api/v2/bridge/status",
    ):
        assert existing in paths, existing
    # 既有 SVG 端点行为不变：空请求 → 422 MISSING_GEOMETRY_INPUT（轴线同 Phase 3 契约）
    r = tc.post("/api/v2/drawing/svg", json={})
    assert r.status_code == 422 and r.json()["error"]["code"] == "MISSING_GEOMETRY_INPUT"
    # 既有白名单产物路由仍在（/api/projects/...）且未被导出路由遮蔽
    assert tc.get("/api/projects").status_code == 200
