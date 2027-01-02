"""D3 导出补齐（模块 J）契约单测：PNG / JPG / SVG / PDF 真导出 + MP4 诚实状态 + 原生工程文件。

覆盖（对应 handoff brief）：
  1. **SVG**：真实 STEP B-rep → 二维工程图 SVG（复用受保护 ``ais.assembly.drawing_svg``）；
     独立 XML 回读校验根节点 / viewBox / 宽高 / 文本（尺寸标注值 100 / 60 / 8）/ 路径非空；
     projection / page / 缺失或不支持文件的结构化错误；
  2. **PNG**：真实软件光栅（numpy z-buffer + Lambert/Blinn-Phong）→ 魔数 ``\\x89PNG\\r\\n\\x1a\\n``、
     IHDR 宽高 / 8-bit RGB、Pillow 回读、像素方差 / 唯一颜色数非单色、逐像素 roundtrip 一致、
     字节确定性、P01/P02/P03 真实几何包围盒与三角面数、视角切换改变图像；
  3. **JPG**：魔数 ``\\xff\\xd8\\xff`` + EOI、Pillow 回读 RGB、像素方差、quality 参数与有损说明、
     非法 quality 拒收、与 PNG 字节不同、确定性；
  4. **PDF**：``%PDF-`` 魔数 + ``%%EOF``、页数 1、A4 横向 MediaBox、嵌入 Image XObject、
     可提取文本（pypdf 或结构回退）包含标题 / 零件名 / 包围盒 / 三角面数、PDF 确定性；
  5. **MP4 诚实状态**：能力 ``available=false`` + reasons（含 ``blender_not_found`` /
     ``mp4_render_pipeline_not_implemented``）+ 实时 probe（blender / ffmpeg），
     ``POST /api/v2/export-d3/mp4`` → 503 ``MP4_PIPELINE_UNAVAILABLE`` 且 ``produced_bytes=0``；
  6. **OpenSCAD (.scad)**：词法白名单校验 + 括号闭合 + 参数注入（字符串 / 未知参数 / 越界 /
     未知形状）全部 422 ``INVALID_PARAMS`` + ``issues``；本机无 openscad CLI → ``cli_verified=false``；
  7. **FreeCAD (.FCMacro / .FCStd)**：``.FCMacro`` 过 ``ast.parse`` + 结构校验 + 参数写入 +
     确定性；``.FCStd`` 诚实 ``available=false / freecad_not_found`` → 503；
  8. **Blender (.py 工程包 / .blend)**：确定性 zip（``render_scene.py`` 过 ``ast.parse``、
     manifest dry_run/executed=false、真实 GLB 资产 roundtrip、泄露扫描干净）；
     ``.blend`` 诚实 ``available=false / blender_not_found`` → 503；
  9. **能力探测** ``GET /api/v2/export-d3/capabilities``：10 种格式逐项 available / kind /
     reason / verified_in_env / cli_verified 与环境探测一致；缺后端时诚实降级；
 10. **独立 router** ``ais/api_export_d3.py``：``MOUNTED_IN_SERVER=True``（统一挂载 D 系列棒），11 条路由；
     主 ``ais/server.py`` 已 include（openapi paths 含 export-d3，零重名）；
 11. **API 端到端**：字节流 + ``Content-Disposition`` + ``X-AIS-Export-*`` 头 + ``?meta=1``；
     夹具 ``fixture=P01``（沙箱真建）与 ``project_id+version``（STEP / 仅 STL）来源；
     路径穿越 / 白名单外 / 符号链接不逃逸 / 缺字段 / 错用字段 / 坏文件全部结构化拒绝且不泄路径；
 12. **受保护守卫**：11 个受保护文件相对 ``8c2deb9``（原基线 ``f5b1f1a``）严格 0 字节；
     ``ais/server.py`` 单列只增不删 ≤ +12 行（统一挂载 D 系列）；
     ``pyproject.toml`` 0 字节、AST 零新依赖、socket 拦截零外呼、新增文件零本机路径 / 密钥、
     ``docs/PROGRESS.md`` 当前状态顶部区块含 D3 记录行（D3 → D2 → D1 相对顺序，允许更新条目如 D4 在其上）。
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import re
import socket
import struct
import subprocess
import zipfile
from pathlib import Path

import build123d as bd
import numpy as np
import pytest
from conftest import load_script, load_spec
from fastapi.testclient import TestClient

from ais.api_export_d3 import (
    API_PREFIX,
    MOUNTED_IN_SERVER,
    build_export_d3_router,
    create_export_d3_app,
)
from ais.config import load_settings
from ais.export import media_and_native as M
from ais.export.geometry_io import ExportFormatError
from ais.export.soft_raster import (
    RasterCamera,
    RasterError,
    parse_hex_color,
    rasterize_mesh,
    validate_camera,
)
from ais.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMMIT = "8c2deb92075c5d1f055ae7f8fe32c7063f7eefe9"  # 原基线（D3 开发期）：f5b1f1aa825efb1055d06d4720fcf8c85f280341
CJK = re.compile(r"[\u4e00-\u9fff]")

PROTECTED = [
    "ais/llm/prompts.py",
    "ais/checks/assertions.py",
    "docs/schema/prompt_lock.m3_v2.json",
    "docs/schema/prompt_lock.m3_v3.json",
    "docs/schema/prompt_lock.m3_v4.json",
    ".github/workflows/ci.yml",
    "docs/schema/cloud_contract.v1.schema.json",
    "docs/schema/cloud_contract.v1_1.schema.json",
    "docs/schema/cloud_contract.v1_2.schema.json",
    "pyproject.toml",
    "ais/assembly/drawing_svg.py",
]

NEW_FILES = [
    REPO_ROOT / "ais" / "export" / "soft_raster.py",
    REPO_ROOT / "ais" / "export" / "media_and_native.py",
    REPO_ROOT / "ais" / "api_export_d3.py",
    Path(__file__).resolve(),
]

ANALYTIC_BBOX_MM = {"P01": [100.0, 60.0, 8.0], "P02": [80.0, 50.0, 60.0], "P03": [120.0, 120.0, 12.0]}
ANALYTIC_VOLUME_MM3 = {"P01": 46923.5, "P02": 64651.7, "P03": 114982.3}


def _have_pillow() -> bool:
    return M._pillow_available()


def _have_reportlab() -> bool:
    return M._reportlab_available()


def _require_pillow() -> None:
    if not _have_pillow():
        pytest.skip("Pillow not installed: media (PNG/JPG/PDF) export tests need Pillow")


def _require_reportlab() -> None:
    _require_pillow()
    if not _have_reportlab():
        pytest.skip("reportlab not installed: PDF export tests need reportlab")


# =========================================================================== #
# 固件
# =========================================================================== #
@pytest.fixture(scope="module")
def box_geom(tmp_path_factory):
    """真实 40×30×10 mm 平板 STEP / STL（体积 12000 mm³，12 三角面）。"""
    d = tmp_path_factory.mktemp("d3-box")
    step = d / "plate_40x30x10.step"
    stl = d / "plate_40x30x10.stl"
    assert bd.export_step(bd.Box(40, 30, 10), str(step))
    assert bd.export_stl(bd.Box(40, 30, 10), str(stl))
    return {"dir": d, "step": step, "stl": stl}


def _part_step(part_runs, name: str) -> Path:
    p = Path(part_runs[name].build["step_path"])
    assert p.is_file(), f"missing STEP artifact for {name}"
    return p


def _part_stl(part_runs, name: str) -> Path:
    p = Path(part_runs[name].build["stl_path"])
    assert p.is_file(), f"missing STL artifact for {name}"
    return p


@pytest.fixture()
def api_env(tmp_path, box_geom, sandbox_config):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    step = allowed / "plate_40x30x10.step"
    stl = allowed / "plate_40x30x10.stl"
    step.write_bytes(box_geom["step"].read_bytes())
    stl.write_bytes(box_geom["stl"].read_bytes())
    (allowed / "garbage.step").write_text("this is not a STEP file", encoding="utf-8")
    (allowed / "empty.stl").write_bytes(b"")
    (allowed / "note.txt").write_text("not geometry", encoding="utf-8")
    outside = tmp_path / "outside.step"
    outside.write_bytes(box_geom["step"].read_bytes())
    app = create_export_d3_app(sandbox_config=sandbox_config, export_allowed_roots=[allowed])
    return {
        "app": app,
        "tc": TestClient(app),
        "allowed": allowed,
        "step": step,
        "stl": stl,
        "outside": outside,
        "tmp": tmp_path,
    }


# =========================================================================== #
# 1) 能力探测：10 种格式诚实状态
# =========================================================================== #
def test_capabilities_contract_and_honest_states():
    doc = M.probe_capabilities()
    assert doc["ok"] is True and doc["module"] == "export_d3"
    assert doc["count"] == 10
    fmts = [f["format"] for f in doc["formats"]]
    assert fmts == list(M.D3_EXPORT_ORDER)
    assert set(fmts) == {"svg", "png", "jpg", "pdf", "mp4", "scad", "fcstd", "fcmacro", "blend", "blender_py"}
    assert doc["available_count"] + doc["unavailable_count"] == 10
    assert "实时探测" in doc["honesty"]

    env = doc["environment"]
    for entry in doc["formats"]:
        for key in ("format", "available", "status", "kind", "media_type", "extensions", "endpoint", "reason", "reasons", "verified_in_env", "cli_verified", "limits", "note"):
            assert key in entry, (entry.get("format"), key)
        assert entry["kind"] in ("binary", "source_script")
        assert isinstance(entry["available"], bool)
        assert entry["status"] == ("available" if entry["available"] else "unavailable")
        if entry["available"]:
            assert entry["reasons"] == []
        else:
            assert bool(entry["reasons"])
            assert entry["verified_in_env"] is False
            assert entry["reason"] == entry["reasons"][0]
        assert entry["endpoint"].startswith("POST /api/v2/export-d3/")

    kinds = {f["format"]: f["kind"] for f in doc["formats"]}
    assert kinds == {
        "svg": "binary",
        "png": "binary",
        "jpg": "binary",
        "pdf": "binary",
        "mp4": "binary",
        "scad": "source_script",
        "fcstd": "binary",
        "fcmacro": "source_script",
        "blend": "binary",
        "blender_py": "source_script",
    }

    idx = doc["format_index"]
    # 永远诚实不可用的 3 项（不依赖渲染器 / 目标应用开启）
    assert idx["mp4"]["available"] is False
    assert "mp4_render_pipeline_not_implemented" in idx["mp4"]["reasons"]
    assert idx["fcstd"]["available"] is False
    assert idx["blend"]["available"] is False

    # 与环境探测一致的动态判定
    geom_ok = env["build123d"]["available"] or env["trimesh"]["available"]
    assert idx["svg"]["available"] == env["build123d"]["available"]
    expected_raster = env["numpy"]["available"] and env["pillow"]["available"] and geom_ok
    assert idx["png"]["available"] == expected_raster
    assert idx["jpg"]["available"] == expected_raster
    assert idx["pdf"]["available"] == (expected_raster and env["reportlab"]["available"])
    assert idx["blender_py"]["available"] == (geom_ok and env["numpy"]["available"])
    # scad / fcmacro 是纯文本源码生成，永远 available 且 cli_verified 跟随本机 CLI
    for fmt, cli_key in (("scad", "openscad"), ("fcmacro", "freecad"), ("blender_py", "blender")):
        entry = next(f for f in doc["formats"] if f["format"] == fmt)
        assert entry["available"] is True and entry["verified_in_env"] is True
        assert entry["cli_verified"] is False
        if not env[cli_key]["available"]:
            assert idx[fmt]["reasons"] == []
            assert (env[cli_key]["reasons"] or [f"{cli_key}_not_found"])[0] in entry["limits"][-1] or "cli_verified=false" in entry["limits"][-1]

    # 本机（aisvenv）实测缺 Blender / FreeCAD / OpenSCAD：理由必须如实写清
    assert env["blender"]["available"] is False and "blender_not_found" in env["blender"]["reasons"]
    assert env["openscad"]["available"] is False and "openscad_not_found" in env["openscad"]["reasons"]
    assert env["freecad"]["available"] is False and "freecad_not_found" in env["freecad"]["reasons"]
    assert "blender_not_found" in idx["mp4"]["reasons"]
    assert "blender_not_found" in idx["blend"]["reasons"]
    assert "freecad_not_found" in idx["fcstd"]["reasons"]
    mp4_entry = next(f for f in doc["formats"] if f["format"] == "mp4")
    assert "ffmpeg" in mp4_entry["probe"] and "blender" in mp4_entry["probe"]
    # ffmpeg 是独立编码器，探测结果必须如实反映运行环境（aisvenv 本机存在且带 libx264；无 ffmpeg 的 CI runner 为 found=false + ffmpeg_not_found）
    ff_info = env["ffmpeg"]
    assert isinstance(ff_info["found"], bool)
    if ff_info["found"]:
        assert ff_info["h264_encoder"] == "libx264"
    else:
        assert ff_info["h264_encoder"] is None and "ffmpeg_not_found" in ff_info["reasons"]
        assert "ffmpeg_not_found" in idx["mp4"]["reasons"]


def test_capabilities_honest_when_backends_missing():
    missing_env = {
        "python": "3.12.0",
        "pillow": {"available": False, "version": None},
        "reportlab": {"available": False, "version": None},
        "numpy": {"available": True, "version": "2.0"},
        "build123d": {"available": True, "version": "0.15.0"},
        "trimesh": {"available": True, "version": "5.2"},
        "pypdf": {"available": False, "version": None},
        "blender": {"available": False, "version": None, "reasons": ["blender_not_found"]},
        "ffmpeg": {"found": False, "version": None, "h264_encoder": None, "reasons": ["ffmpeg_not_found"]},
        "openscad": {"available": False, "version": None, "reasons": ["openscad_not_found"]},
        "freecad": {"available": False, "version": None, "reasons": ["freecad_not_found"]},
    }
    doc = M.probe_capabilities(missing_env)
    idx = doc["format_index"]
    for fmt in ("png", "jpg"):
        assert idx[fmt]["available"] is False
        assert "pillow_unavailable" in idx[fmt]["reasons"]
        assert idx[fmt]["verified_in_env"] is False
    assert idx["pdf"]["available"] is False
    assert "reportlab_unavailable" in idx["pdf"]["reasons"] and "pillow_unavailable" in idx["pdf"]["reasons"]
    assert idx["svg"]["available"] is True  # build123d 仍在
    assert "ffmpeg_not_found" in idx["mp4"]["reasons"] and "blender_not_found" in idx["mp4"]["reasons"]
    assert idx["scad"]["available"] is True and idx["fcmacro"]["available"] is True

    # 即使 Blender + ffmpeg + FreeCAD 都在，本模块也不假装拥有 MP4/.blend/.FCStd 二进制写出
    rich_env = dict(missing_env)
    rich_env["pillow"] = {"available": True, "version": "13.0.0"}
    rich_env["reportlab"] = {"available": True, "version": "5.1.0"}
    rich_env["blender"] = {"available": True, "version": "4.2.1", "reasons": []}
    rich_env["ffmpeg"] = {"found": True, "version": "9.0.2", "h264_encoder": "libx264", "reasons": []}
    rich_env["freecad"] = {"available": True, "version": "0.21.2", "reasons": []}
    doc2 = M.probe_capabilities(rich_env)
    idx2 = doc2["format_index"]
    assert idx2["mp4"]["available"] is False
    assert idx2["mp4"]["reason"] == "mp4_render_pipeline_not_implemented"
    assert idx2["blend"]["available"] is False
    assert "blend_binary_not_implemented_use_blender_py_bundle" in idx2["blend"]["reasons"]
    assert idx2["fcstd"]["available"] is False
    assert "fcstd_binary_not_implemented_use_fcmacro" in idx2["fcstd"]["reasons"]


# =========================================================================== #
# 2) SVG 真导出 + 独立 XML 回读
# =========================================================================== #
def test_svg_export_p01_real_readback(part_runs):
    step = _part_step(part_runs, "P01")
    res = M.export_svg_from_step(step, part_name="P01 Mount Plate", date="2027-01-01", stem="P01")
    assert res.fmt == "svg" and res.media_type == "image/svg+xml" and res.filename == "P01.svg"
    assert res.data[:5] == b"<?xml" and b"<svg" in res.data
    rb = res.metadata["readback"]
    assert rb["ok"] is True
    assert rb["root_is_svg"] is True and rb["viewbox"] == "0 0 420 297"
    assert rb["viewbox_valid"] is True and rb["has_positive_size"] is True
    assert (rb["width_mm"], rb["height_mm"]) == (420.0, 297.0)
    assert rb["text_count"] >= 10 and rb["path_count"] >= 10
    assert rb["has_text"] is True and rb["has_geometry"] is True
    for token in ("100", "60", "8", "P01 Mount Plate"):
        assert token in rb["texts_sample"], f"SVG missing expected text {token!r}"
    assert rb["dimension_labels_present"] is True
    dims = {d["id"]: d["value_mm"] for d in res.metadata["dimensions"]}
    assert dims == {"length": 100.0, "height": 8.0, "width": 60.0}
    assert res.metadata["page"] == "A3" and res.metadata["projection"] == "third"
    assert res.metadata["verified_in_env"] is True
    assert res.metadata["geometry"]["step_path"] is None  # 不回显本机路径
    assert res.metadata["source"]["basename"] == step.name
    assert res.headers()["X-AIS-Export-Format"] == "svg"

    # 确定性（固定 date）
    again = M.export_svg_from_step(step, part_name="P01 Mount Plate", date="2027-01-01", stem="P01")
    assert again.data == res.data
    # 第一角法 / A4 页输出真实变化
    first = M.export_svg_from_step(step, part_name="P01 Mount Plate", date="2027-01-01", projection="first", page="A4")
    assert first.data != res.data
    assert first.metadata["page_size_mm"] == [297.0, 210.0]
    assert "First-angle" in (first.metadata["projection_label"] or first.metadata["projection"])


def test_svg_rejects_bad_inputs_structured(part_runs, tmp_path):
    step = _part_step(part_runs, "P01")
    with pytest.raises(M.D3ExportError) as e:
        M.export_svg_from_step(step, projection="isometric")
    assert e.value.code == "INVALID_PARAMETER"
    with pytest.raises(M.D3ExportError) as e:
        M.export_svg_from_step(step, page="A0")
    assert e.value.code == "INVALID_PARAMETER"
    with pytest.raises(M.D3ExportError) as e:
        M.export_svg_from_step(tmp_path / "missing.step")
    assert e.value.code == "FILE_NOT_FOUND"
    bad = tmp_path / "garbage.step"
    bad.write_text("not a step", encoding="utf-8")
    with pytest.raises(M.D3ExportError) as e:
        M.export_svg_from_step(bad)
    assert e.value.code in ("GEOMETRY_LOAD_FAILED", "INVALID_PARAMETER")


# =========================================================================== #
# 3) PNG / JPG 真实软件光栅
# =========================================================================== #
def test_png_real_raster_p01_p02_p03(part_runs):
    _require_pillow()
    for name in ("P01", "P02", "P03"):
        step = _part_step(part_runs, name)
        res = M.export_png_from_source(step, width=480, height=360, supersample=1, stem=name)
        assert res.fmt == "png" and res.media_type == "image/png" and res.filename == f"{name}.png"
        assert res.data[:8] == b"\x89PNG\r\n\x1a\n"
        rb = res.metadata["readback"]
        assert rb["ok"] is True and rb["verified_in_env"] is True
        assert (rb["ihdr_width"], rb["ihdr_height"], rb["bit_depth"], rb["color_type"]) == (480, 360, 8, 2)
        assert rb["pillow_format"] == "PNG" and rb["pillow_mode"] == "RGB" and rb["pillow_size"] == [480, 360]
        assert rb["not_single_color"] is True
        assert rb["pixel_luminance_variance"] > 50.0 and rb["unique_colors"] > 10
        assert rb["pixel_roundtrip_exact"] is True
        raster = res.metadata["raster"]
        assert raster["renderer"] == "ais.export.soft_raster.v1"
        assert raster["triangles_drawn"] > 0 and raster["triangles_total"] == res.metadata["source"]["triangles"]
        assert 0.05 < raster["coverage_fraction"] < 0.9
        # 真实几何元数据（包围盒 / 体积 / 面数）与解析值一致
        bbox = res.metadata["bbox_mm"]
        assert np.allclose(bbox, ANALYTIC_BBOX_MM[name], atol=0.15), (name, bbox)
        vol = res.metadata["source"]["volume_mm3"]
        assert abs(vol - ANALYTIC_VOLUME_MM3[name]) / ANALYTIC_VOLUME_MM3[name] < 0.02, (name, vol)
        assert res.metadata["source"]["triangles"] >= (1000 if name != "P02" else 500)
        # 确定性：同输入同字节
        again = M.export_png_from_source(step, width=480, height=360, supersample=1, stem=name)
        assert again.data == res.data

    # P01 与 P02 图像不同（不是同一张占位图）
    p01 = M.export_png_from_source(_part_step(part_runs, "P01"), width=240, height=180, supersample=1)
    p02 = M.export_png_from_source(_part_step(part_runs, "P02"), width=240, height=180, supersample=1)
    assert p01.data != p02.data


def test_png_render_is_geometry_driven(box_geom):
    _require_pillow()
    step, stl = box_geom["step"], box_geom["stl"]
    res = M.export_png_from_source(step, width=320, height=240, supersample=1, background="#112233", material_color="#AABBCC")
    rb = res.metadata["readback"]
    assert rb["ok"] is True
    # 背景色真实写入图像（四角像素 = 背景色）
    from PIL import Image

    im = Image.open(io.BytesIO(res.data)).convert("RGB")
    assert im.getpixel((0, 0)) == (0x11, 0x22, 0x33)
    assert im.getpixel((319, 239)) == (0x11, 0x22, 0x33)
    assert res.metadata["raster"]["background"] == "#112233"
    assert res.metadata["raster"]["material_color"] == "#AABBCC"
    # 内容包围盒完整在画面内且占比合理
    x0, y0, x1, y1 = res.metadata["raster"]["content_bbox_px"]
    assert 0 <= x0 < x1 < 320 and 0 <= y0 < y1 < 240
    assert (x1 - x0) > 100 and (y1 - y0) > 60

    # 视角改变 → 像素结果改变（真实旋转相机）
    az0 = M.export_png_from_source(step, width=240, height=180, azimuth_deg=0.0, elevation_deg=0.0, supersample=1)
    az35 = M.export_png_from_source(step, width=240, height=180, azimuth_deg=35.0, elevation_deg=25.0, supersample=1)
    assert az0.data != az35.data
    assert az0.metadata["raster"]["azimuth_deg"] == 0.0
    # supersample=2 抗锯齿输出与 1 不同但同样有效
    ss2 = M.export_png_from_source(step, width=240, height=180, supersample=2)
    assert ss2.metadata["raster"]["supersample"] == 2
    assert ss2.metadata["readback"]["ok"] is True and ss2.data != az35.data

    # STL 网格源也能真渲染
    stl_res = M.export_png_from_source(stl, width=240, height=180, supersample=1)
    assert stl_res.metadata["source"]["format"] == "stl"
    assert stl_res.metadata["readback"]["ok"] is True
    assert np.allclose(stl_res.metadata["bbox_mm"], [40.0, 30.0, 10.0], atol=1e-6)
    assert abs(stl_res.metadata["source"]["volume_mm3"] - 12000.0) < 1.0

    # 非法参数结构化拒绝
    for kwargs in (
        {"width": 32},
        {"height": 5000},
        {"width": True},
        {"elevation_deg": 90.0},
        {"background": "red"},
        {"material_color": "#12345"},
    ):
        with pytest.raises(M.D3ExportError) as e:
            M.export_png_from_source(step, **kwargs)
        assert e.value.code == "INVALID_PARAMETER", kwargs


def test_jpg_real_encoding_and_lossy_note(box_geom):
    _require_pillow()
    step = box_geom["step"]
    res = M.export_jpg_from_source(step, width=320, height=240, quality=70, supersample=1, stem="plate")
    assert res.fmt == "jpg" and res.media_type == "image/jpeg" and res.filename == "plate.jpg"
    assert res.data[:3] == b"\xff\xd8\xff" and res.data[-2:] == b"\xff\xd9"
    rb = res.metadata["readback"]
    assert rb["ok"] is True and rb["verified_in_env"] is True
    assert rb["pillow_format"] == "JPEG" and rb["pillow_mode"] == "RGB" and rb["pillow_size"] == [320, 240]
    assert rb["not_single_color"] is True and rb["pixel_luminance_variance"] > 50.0
    assert res.metadata["lossy"] is True and res.metadata["lossless"] is False
    assert res.metadata["jpeg_quality"] == 70 and res.metadata["subsampling"] == "4:2:0"
    assert "quality=70" in res.metadata["lossy_note"] and "有损" in res.metadata["lossy_note"]
    # 与同输入 PNG 字节不同（真 JPEG，不是改扩展名）
    png = M.export_png_from_source(step, width=320, height=240, supersample=1)
    assert png.data[:8] != res.data[:8] and png.data != res.data
    # 确定性 + quality 真实生效
    again = M.export_jpg_from_source(step, width=320, height=240, quality=70, supersample=1, stem="plate")
    assert again.data == res.data
    hi = M.export_jpg_from_source(step, width=320, height=240, quality=95, supersample=1, stem="plate")
    assert hi.metadata["jpeg_quality"] == 95 and hi.data != res.data
    assert len(hi.data) > len(res.data)
    # 非法 quality 拒收
    for bad in (0, 96, -5, True, "90"):
        with pytest.raises(M.D3ExportError) as e:
            M.export_jpg_from_source(step, quality=bad)  # type: ignore[arg-type]
        assert e.value.code == "INVALID_PARAMETER", bad


# =========================================================================== #
# 4) PDF 真文档
# =========================================================================== #
def test_pdf_real_document_readback(part_runs):
    _require_reportlab()
    step = _part_step(part_runs, "P01")
    res = M.export_pdf_from_source(
        step,
        part_name="P01 Mount Plate",
        width=480,
        height=360,
        supersample=1,
        stem="P01",
        date_text="2027-01-02",
    )
    assert res.fmt == "pdf" and res.media_type == "application/pdf" and res.filename == "P01.pdf"
    assert res.data[:5] == b"%PDF-" and b"%%EOF" in res.data[-2048:]
    rb = res.metadata["readback"]
    assert rb["ok"] is True and rb["verified_in_env"] is True
    assert rb["magic_ok"] is True and rb["eof_marker_ok"] is True
    assert rb["pages"] == 1
    assert rb["has_image_xobject"] is True and rb["has_text_operator"] is True
    assert res.metadata["page"] == "A4"
    assert res.metadata["page_size_pt"] == pytest.approx([841.89, 595.28], abs=0.05)
    assert rb["page_size_pt"] == pytest.approx([841.89, 595.28], abs=0.1)
    if rb["text_extraction"] == "pypdf":
        assert rb["has_extractable_text"] is True and rb["expected_text_found"] is True
        assert rb["text_char_count"] > 120
        sample = rb["text_sample"]
        for token in ("AI Design Studio", "P01 Mount Plate", "Bounding box (mm): 100 x 60 x 8", "triangles: 1708"):
            assert token in sample, token
    # 嵌入图像就是真实 PNG 光栅（独立回读）
    emb = res.metadata["embedded_image"]
    assert emb["bytes"] > 1000 and re.fullmatch(r"[0-9a-f]{64}", emb["sha256"])
    assert emb["format"] == "png" and (emb["width"], emb["height"]) == (480, 360)
    assert res.metadata["source"]["triangles"] == 1708
    assert res.metadata["bbox_mm"] == pytest.approx([100.0, 60.0, 8.0], abs=0.15)
    assert res.metadata["text_lines"]
    # 确定性
    again = M.export_pdf_from_source(
        step, part_name="P01 Mount Plate", width=480, height=360, supersample=1, stem="P01", date_text="2027-01-02"
    )
    assert again.data == res.data
    # 只支持 A4 横向
    with pytest.raises(M.D3ExportError) as e:
        M.export_pdf_from_source(step, page="A3")
    assert e.value.code == "INVALID_PARAMETER"


def test_verifiers_reject_garbage_and_fake_files(tmp_path):
    _require_pillow()
    assert M.verify_png_bytes(b"not a png").get("ok") is False
    assert M.verify_jpg_bytes(b"not a jpg").get("ok") is False
    assert M.verify_pdf_bytes(b"%PDF-1.4\nno eof here").get("ok") is False
    assert M.verify_svg_bytes(b"not xml at all").get("ok") is False
    assert M.verify_svg_bytes(b"<svg></svg>").get("ok") is False
    assert M.verify_svg_bytes(b"<html><body>hello</body></html>").get("ok") is False
    # 纯色 PNG（明显假图）必须被像素方差校验拒收
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (255, 255, 255)).save(buf, format="PNG")
    rb = M.verify_png_bytes(buf.getvalue(), expected_size=(64, 64))
    assert rb["ok"] is False and "image_looks_single_color" in rb["issues"]
    # 尺寸不符被拒
    assert "size_mismatch" in M.verify_png_bytes(buf.getvalue(), expected_size=(128, 64))["issues"]
    # PNG 魔数对但内容截断
    assert M.verify_png_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 10).get("ok") is False


# =========================================================================== #
# 5) MP4 诚实状态（绝不假造）
# =========================================================================== #
def test_mp4_capability_and_post_honest_unavailable(api_env):
    probe = M.probe_mp4()
    assert probe["available"] is False
    assert probe["reason"] == "mp4_render_pipeline_not_implemented"
    assert "blender_not_found" in probe["reasons"]
    assert probe["probe"]["blender"]["available"] is False
    ff_probe = probe["probe"]["ffmpeg"]
    assert isinstance(ff_probe["found"], bool)
    if ff_probe["found"]:
        assert ff_probe["h264_encoder"] == "libx264"
    else:
        assert "ffmpeg_not_found" in probe["reasons"] and "ffmpeg_not_found" in ff_probe["reasons"]
    assert "占位" in probe["note"] or "placeholder" in probe["note"].lower() or "绝不" in probe["note"]

    r = api_env["tc"].post("/api/v2/export-d3/mp4", json={})
    assert r.status_code == 503
    assert r.headers["content-type"].startswith("application/json")
    body = r.json()
    assert body["ok"] is False
    err = body["error"]
    assert err["code"] == "MP4_PIPELINE_UNAVAILABLE" and err["format"] == "mp4"
    assert "mp4_render_pipeline_not_implemented" in err["reasons"]
    assert "blender_not_found" in err["reasons"]
    assert err["produced_bytes"] == 0
    assert err["probe"]["ffmpeg"]["found"] is ff_probe["found"] and err["probe"]["ffmpeg"]["h264_encoder"] == ff_probe["h264_encoder"]
    # 响应绝不是 mp4 字节
    assert r.content[:4] != b"\x00\x00\x00\x1c" and b"ftyp" not in r.content[:64]


def test_blend_and_fcstd_honest_unavailable(api_env):
    for fmt, code, reason in (
        ("blend", "BLENDER_UNAVAILABLE", "blender_not_found"),
        ("fcstd", "FREECAD_UNAVAILABLE", "freecad_not_found"),
    ):
        r = api_env["tc"].post(f"/api/v2/export-d3/{fmt}", json={})
        assert r.status_code == 503, fmt
        body = r.json()
        assert body["ok"] is False
        err = body["error"]
        assert err["code"] == code and err["format"] == fmt
        assert reason in err["reasons"]
        assert err["produced_bytes"] == 0
        assert r.headers["content-type"].startswith("application/json")


def test_ffmpeg_and_freecad_probe_functions_are_injectable():
    # ffmpeg 缺失
    out = M.probe_ffmpeg(which=lambda name: None)
    assert out["found"] is False and out["reasons"] == ["ffmpeg_not_found"]
    # ffmpeg 存在但缺 h264 编码器
    out2 = M.probe_ffmpeg(
        which=lambda name: "/usr/local/bin/ffmpeg",
        runner=lambda cmd: subprocess.CompletedProcess(cmd, 0, "ffmpeg version 9.0.2-test\n", "")
        if "-version" in cmd
        else subprocess.CompletedProcess(cmd, 0, " V....D mpeg4  MPEG-4 part 2\n", ""),
    )
    assert out2["found"] is True and out2["version"] == "9.0.2-test"
    assert out2["h264_encoder"] is None and "ffmpeg_h264_encoder_not_found" in out2["reasons"]
    # FreeCAD 缺失 / 版本过旧格式
    out3 = M.probe_freecad(which=lambda name: None, exists_fn=lambda p: False)
    assert out3["available"] is False and out3["reasons"] == ["freecad_not_found"]
    out4 = M.probe_freecad(
        which=lambda name: "/usr/bin/freecadcmd",
        version_runner=lambda exe: subprocess.CompletedProcess([exe], 0, "FreeCAD 0.21.2\n", ""),
    )
    assert out4["available"] is True and out4["version"] == "0.21.2"
    out5 = M.probe_freecad(which=lambda name: "/usr/bin/freecadcmd", version_runner=lambda exe: "garbage output")
    assert out5["available"] is False and out5["reasons"] == ["freecad_version_unparseable"]


# =========================================================================== #
# 6) 原生工程文件：OpenSCAD .scad
# =========================================================================== #
def test_native_scad_export_syntax_and_cli_honesty():
    from ais.engines.openscad_adapter import validate_scad_script

    defaults = {
        "box": {"length": 50.0, "width": 30.0, "height": 12.5},
        "cylinder": {"radius": 12.0, "height": 40.0},
        "mounting_plate": {"plate_length": 100.0, "plate_width": 60.0, "thickness": 8.0, "hole_diameter": 6.0, "margin": 12.0},
    }
    probe = M._openscad_probe()
    for shape, params in defaults.items():
        res = M.export_scad(shape, params, part_name=f"{shape}_demo", verify_cli=True)
        text = res.data.decode("utf-8")
        assert res.fmt == "scad" and res.filename == f"{shape}_demo.scad"
        assert "// Units: millimeters (mm)" in text
        assert f"// shape: {shape}" in text
        validate_scad_script(text)  # 词法白名单通过
        st = res.metadata["structure"]
        assert st["ok"] is True and st["validator_ok"] is True and st["balanced_delimiters"] is True
        assert st["has_primitive"] is True and text.rstrip().endswith((";", "}"))
        assert res.metadata["units"] == "mm" and res.metadata["shape"] == shape
        assert res.metadata["params"] == pytest.approx(params)
        # 参数值真实写入脚本
        for key, val in params.items():
            lit = str(int(val)) if float(val).is_integer() else str(val)
            assert f"{key} = {lit};" in text, (shape, key)
        # 本机无 openscad CLI：诚实 cli_verified=false + 原因
        assert res.metadata["cli_verified"] is False
        assert res.headers()["X-AIS-Export-Cli-Verified"] == "false"
        cli = res.metadata["cli_verification"]
        assert cli["cli_available"] == probe["available"]
        assert cli["cli_verified"] is False
        if not probe["available"]:
            assert cli["reason"] == "openscad_not_found"
        # 确定性
        assert M.export_scad(shape, params, part_name=f"{shape}_demo", verify_cli=False).data == res.data

    # 参数注入 / 未知参数 / 越界 / 未知形状全部结构化拒收（绝不生成带注入的脚本）
    bad_cases = [
        ("box", {"length": "10; cube(99)"}),
        ("box", {"length": 50, "evil": 1}),
        ("box", {"length": 99999}),
        ("box", {"length": True}),
        ("box", {"length": float("nan")}),
        ("unknown_shape", {}),
        ("mounting_plate", {"plate_length": 20, "plate_width": 20, "hole_diameter": 25, "margin": 5}),
    ]
    for shape, params in bad_cases:
        with pytest.raises(M.D3ExportError) as e:
            M.export_scad(shape, params)
        assert e.value.code == "INVALID_PARAMS", (shape, params)
        assert e.value.details.get("issues"), (shape, params)
    # verify_scad_with_cli 在无 CLI 时绝不启动子进程，诚实返回
    cli = M.verify_scad_with_cli("cube([1,1,1]);")
    assert cli["cli_verified"] is False
    if not probe["available"]:
        assert cli["cli_available"] is False and cli["reason"] == "openscad_not_found"


# =========================================================================== #
# 7) 原生工程文件：FreeCAD .FCMacro
# =========================================================================== #
def test_native_fcmacro_export_ast_and_honesty():
    res_map = {
        "box": {"length": 50.0, "width": 30.0, "height": 12.5},
        "cylinder": {"radius": 12.0, "height": 40.0},
        "mounting_plate": {"plate_length": 100.0, "plate_width": 60.0, "thickness": 8.0, "hole_diameter": 6.0, "margin": 12.0},
    }
    for shape, params in res_map.items():
        res = M.export_fcmacro(shape, params, part_name=f"{shape}_demo")
        text = res.data.decode("utf-8")
        assert res.fmt == "fcmacro" and res.filename == f"{shape}_demo.FCMacro"
        tree = ast.parse(text)  # 过 ast.parse
        assert isinstance(tree, ast.Module)
        assert "import FreeCAD as App" in text and "import Part" in text
        assert f"SHAPE = {json.dumps(shape)}" in text
        assert f"PARAMS = {json.dumps({k: float(params[k]) for k in sorted(params)})}" in text
        assert "Part.makeBox(" in text and "doc.addObject(" in text
        st = res.metadata["structure"]
        assert st["ok"] is True and st["ast_parse_ok"] is True
        assert st["has_freecad_import"] is True and st["has_part_import"] is True
        assert st["has_document_builder"] is True and "build_shape" in st["functions"]
        assert res.metadata["units"] == "mm" and res.metadata["cli_verified"] is False
        cli = res.metadata["cli_verification"]
        assert cli["cli_available"] is False and cli["reason"] == "freecad_not_found"
        if shape == "mounting_plate":
            assert "plate.cut(cutter)" in text and "Part.makeCylinder(" in text
        # 确定性
        assert M.export_fcmacro(shape, params, part_name=f"{shape}_demo").data == res.data

    for shape, params in (
        ("box", {"length": "10; import os"}),
        ("box", {"unknown_key": 1}),
        ("box", {"length": -3}),
        ("nope", {}),
    ):
        with pytest.raises(M.D3ExportError) as e:
            M.export_fcmacro(shape, params)
        assert e.value.code == "INVALID_PARAMS", (shape, params)
        assert e.value.details.get("issues")


# =========================================================================== #
# 8) 原生工程文件：Blender .py 工程包
# =========================================================================== #
def test_blender_py_bundle_ast_manifest_and_honesty(box_geom):
    step, stl = box_geom["step"], box_geom["stl"]
    res = M.export_blender_py_bundle(step, stem="plate", mode="preview", resolution_x=640, resolution_y=480, samples=16)
    assert res.fmt == "blender_py" and res.media_type == "application/zip"
    assert res.filename == "plate_blender.zip"
    zf = zipfile.ZipFile(io.BytesIO(res.data))
    names = sorted(zf.namelist())
    assert names == ["README_BLENDER.txt", "assets/plate.glb", "render_scene.py", "scene_manifest.json"]
    script = zf.read("render_scene.py").decode("utf-8")
    tree = ast.parse(script)
    assert isinstance(tree, ast.Module) and "import bpy" in script
    manifest = json.loads(zf.read("scene_manifest.json").decode("utf-8"))
    assert manifest["manifest_version"] == "ais.render.bundle.v1"
    assert manifest["dry_run"] is True and manifest["executed"] is False and manifest["has_rendered_output"] is False
    assert manifest["mode"] == "preview"
    assert manifest["scene"]["render"]["resolution_x"] == 640 and manifest["scene"]["render"]["resolution_y"] == 480
    assert manifest["assets"][0]["source_file"] == "plate.glb" and manifest["assets"][0]["embedded"] is True
    glb = zf.read("assets/plate.glb")
    assert glb[:4] == b"glTF"
    assert res.metadata["checks"] == {
        "ast_parse_ok": True,
        "entries_ok": True,
        "manifest_ok": True,
        "asset_roundtrip_ok": True,
        "leak_scan_clean": True,
        "has_bpy": True,
    }
    assert res.metadata["bundle"]["dry_run"] is True and res.metadata["bundle"]["executed"] is False
    assert res.metadata["bundle"]["has_rendered_output"] is False
    assert res.metadata["bundle"]["script_sha256"] == hashlib.sha256(script.encode("utf-8")).hexdigest()
    assert res.metadata["cli_verified"] is False
    assert res.metadata["cli_verification"]["reason"] == "blender_not_found"
    # 无本机路径 / 密钥形态泄漏
    from ais.render.blender_export import scan_text_for_leaks

    for text in (script, zf.read("README_BLENDER.txt").decode("utf-8"), zf.read("scene_manifest.json").decode("utf-8")):
        assert scan_text_for_leaks(text) == []
    # 确定性
    again = M.export_blender_py_bundle(step, stem="plate", mode="preview", resolution_x=640, resolution_y=480, samples=16)
    assert again.data == res.data
    # mode=render 与 STL 源
    r2 = M.export_blender_py_bundle(step, stem="plate", mode="render", resolution_x=640, resolution_y=480, samples=16)
    assert json.loads(zipfile.ZipFile(io.BytesIO(r2.data)).read("scene_manifest.json"))["mode"] == "render"
    stl_bundle = M.export_blender_py_bundle(stl, stem="plate")
    assert stl_bundle.metadata["source"]["format"] == "stl"
    # 非法参数 / 文件
    with pytest.raises(M.D3ExportError) as e:
        M.export_blender_py_bundle(step, mode="cinematic")
    assert e.value.code == "INVALID_PARAMETER"
    with pytest.raises(M.D3ExportError) as e:
        M.export_blender_py_bundle(step, material="unobtainium")
    assert e.value.code == "UNKNOWN_MATERIAL"
    with pytest.raises(M.D3ExportError) as e:
        M.export_blender_py_bundle(box_geom["dir"] / "missing.step")
    assert e.value.code == "FILE_NOT_FOUND"
    with pytest.raises(M.D3ExportError) as e:
        M.export_blender_py_bundle(step, resolution_x=16)
    assert e.value.code == "INVALID_PARAMETER"


# =========================================================================== #
# 9) 软件光栅单元（直接调用）
# =========================================================================== #
def test_soft_raster_helpers_validate_and_rasterize_directly():
    assert parse_hex_color("#A1B2C3") == (0xA1, 0xB2, 0xC3)
    for bad in ("A1B2C3", "#12345", "#GGGGGG", 123):
        with pytest.raises(RasterError):
            parse_hex_color(bad)  # type: ignore[arg-type]
    cam = validate_camera(128, 96, 10.0, 20.0)
    assert cam == RasterCamera(azimuth_deg=10.0, elevation_deg=20.0, width=128, height=96)
    for args in ((10, 96, 0, 0), (128, 96, 0, 90), (128, True, 0, 0), (128, 96, float("nan"), 0)):
        with pytest.raises(RasterError):
            validate_camera(*args)

    # 手写四面体网格（4 顶点 / 4 面）→ 真实 z-buffer 渲染
    v = np.array([[0, 0, 0], [40, 0, 0], [0, 30, 0], [0, 0, 20]], dtype=np.float64)
    f = np.array([[0, 2, 1], [0, 1, 3], [1, 2, 3], [2, 0, 3]], dtype=np.int64)
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    n = np.cross(b - a, c - a)
    n = n / np.linalg.norm(n, axis=1, keepdims=True)
    rgb, stats = rasterize_mesh(v, f, n, camera=RasterCamera(width=160, height=120, azimuth_deg=35.0, elevation_deg=25.0))
    assert rgb.shape == (120, 160, 3) and rgb.dtype == np.uint8
    assert stats["triangles_total"] == 4 and stats["triangles_drawn"] >= 1
    assert stats["coverage_fraction"] > 0.02 and stats["pixel_luminance_std"] > 5.0
    assert stats["unique_colors"] >= 2
    # 空网格 / 非法网格被拒
    with pytest.raises(RasterError):
        rasterize_mesh(np.zeros((0, 3)), np.zeros((0, 3), dtype=int), np.zeros((0, 3)))
    with pytest.raises(RasterError):
        rasterize_mesh(v, f, n, supersample=3)


# =========================================================================== #
# 10) API：capabilities + router 已统一挂载进主 server
# =========================================================================== #
def test_router_mounted_in_main_app_and_route_inventory(tmp_path):
    assert MOUNTED_IN_SERVER is True
    router = build_export_d3_router()
    paths = [getattr(r, "path", None) for r in router.routes]
    assert len(paths) == 11
    assert f"{API_PREFIX}/capabilities" in paths
    for fmt in M.D3_EXPORT_ORDER:
        assert M.D3_ENDPOINTS[fmt].split(" ", 1)[1] in paths
    for r in router.routes:
        for method in getattr(r, "methods", set()) or set():
            if method in ("POST",):
                assert getattr(r, "path", "").startswith(API_PREFIX)

    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    main = create_app(settings=settings, enable_live_vlm=False)
    main_paths = set(main.openapi()["paths"].keys())
    assert all(f"/api/v2/export-d3/{'blender-py' if f == 'blender_py' else f}" in main_paths for f in M.D3_EXPORT_ORDER)
    assert f"{API_PREFIX}/capabilities" in main_paths
    # 现有路由仍在
    for existing in ("/api/v2/export/glb", "/api/v2/export/formats", "/api/v2/drawing/svg", "/api/v2/render/status"):
        assert existing in main_paths
    tc = TestClient(main)
    r = tc.get("/api/v2/export-d3/capabilities")
    assert r.status_code == 200
    doc = r.json()
    assert doc["ok"] is True and doc["count"] == 10 and doc["mounted_in_server"] is True
    assert len(doc["routes"]) == 11


def test_api_capabilities_and_error_envelope(api_env):
    tc = api_env["tc"]
    r = tc.get("/api/v2/export-d3/capabilities")
    assert r.status_code == 200
    doc = r.json()
    assert doc["module"] == "export_d3" and doc["count"] == 10
    assert doc["mounted_in_server"] is True
    idx = doc["format_index"]
    assert idx["mp4"]["available"] is False and idx["mp4"]["kind"] == "binary"
    assert idx["scad"]["kind"] == "source_script" and idx["fcmacro"]["kind"] == "source_script"
    assert idx["blender_py"]["kind"] == "source_script"
    entry_map = {f["format"]: f for f in doc["formats"]}
    assert entry_map["mp4"]["probe"]["blender"]["available"] is False
    ff_cap = entry_map["mp4"]["probe"]["ffmpeg"]
    assert isinstance(ff_cap["found"], bool)
    if ff_cap["found"]:
        assert ff_cap["h264_encoder"] == "libx264"
    else:
        assert "ffmpeg_not_found" in idx["mp4"]["reasons"] and "ffmpeg_not_found" in ff_cap["reasons"]
    assert "cli_verified" in entry_map["scad"] and entry_map["scad"]["cli_verified"] is False
    assert entry_map["scad"]["verified_in_env"] is True


# =========================================================================== #
# 11) API：真导出端到端（字节 + 头 + meta）
# =========================================================================== #
def test_api_media_exports_end_to_end(api_env):
    _require_reportlab()
    tc = api_env["tc"]
    step = str(api_env["step"])

    # --- SVG ---
    r = tc.post("/api/v2/export-d3/svg", json={"step_path": step, "part_name": "Plate 40x30x10", "date": "2027-01-01"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("image/svg+xml")
    assert r.headers["content-disposition"] == 'attachment; filename="plate_40x30x10.svg"'
    assert r.headers["x-ais-export-format"] == "svg"
    assert r.headers["x-ais-export-bytes"] == str(len(r.content))
    assert r.headers["x-ais-export-sha256"] == hashlib.sha256(r.content).hexdigest()
    assert r.headers["x-ais-export-verified"] == "true"
    assert M.verify_svg_bytes(r.content)["ok"] is True

    r_meta = tc.post("/api/v2/export-d3/svg?meta=1", json={"step_path": step, "part_name": "Plate 40x30x10", "date": "2027-01-01"})
    assert r_meta.status_code == 200
    j = r_meta.json()
    assert j["ok"] is True and j["format"] == "svg" and j["download"]["filename"] == "plate_40x30x10.svg"
    assert j["download"]["sha256"] == hashlib.sha256(r.content).hexdigest()
    assert "dimensions" in j and "readback" in j

    # --- PNG ---
    r = tc.post("/api/v2/export-d3/png", json={"step_path": step, "width": 320, "height": 240, "supersample": 1})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/png"
    assert r.headers["content-disposition"] == 'attachment; filename="plate_40x30x10.png"'
    assert r.headers["x-ais-export-image-px"] == "320x240"
    assert r.headers["x-ais-export-bbox-mm"] == "40,30,10"
    png = M.verify_png_bytes(r.content, expected_size=(320, 240))
    assert png["ok"] is True and png["not_single_color"] is True

    # --- JPG ---
    r = tc.post("/api/v2/export-d3/jpg", json={"step_path": step, "width": 320, "height": 240, "supersample": 1, "jpeg_quality": 82})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/jpeg"
    assert r.headers["content-disposition"] == 'attachment; filename="plate_40x30x10.jpg"'
    jpg = M.verify_jpg_bytes(r.content, expected_size=(320, 240))
    assert jpg["ok"] is True and jpg["pillow_format"] == "JPEG" and jpg["pillow_mode"] == "RGB"
    rj = tc.post(
        "/api/v2/export-d3/jpg?meta=1",
        json={"step_path": step, "width": 320, "height": 240, "supersample": 1, "jpeg_quality": 82},
    )
    assert rj.status_code == 200
    assert rj.json()["jpeg_quality"] == 82 and rj.json()["lossy"] is True and "quality=82" in rj.json()["lossy_note"]

    # --- PDF ---
    r = tc.post(
        "/api/v2/export-d3/pdf",
        json={"step_path": step, "part_name": "Plate 40x30x10", "width": 400, "height": 300, "supersample": 1, "date": "2027-01-02"},
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/pdf")
    assert r.headers["content-disposition"] == 'attachment; filename="plate_40x30x10.pdf"'
    assert r.headers["x-ais-export-pages"] == "1"
    pdf = M.verify_pdf_bytes(r.content, expected_text=["AI Design Studio", "Plate 40x30x10"])
    assert pdf["ok"] is True and pdf["pages"] == 1
    rpm = tc.post(
        "/api/v2/export-d3/pdf?meta=1",
        json={"step_path": step, "part_name": "Plate 40x30x10", "width": 400, "height": 300, "supersample": 1, "date": "2027-01-02"},
    )
    assert rpm.status_code == 200 and rpm.json()["pages"] == 1 and rpm.json()["page"] == "A4"

    # --- STL 源：png/jpg/pdf 可导；svg 明确 422 ---
    stl = str(api_env["stl"])
    r = tc.post("/api/v2/export-d3/png", json={"stl_path": stl, "width": 200, "height": 150, "supersample": 1})
    assert r.status_code == 200 and M.verify_png_bytes(r.content, expected_size=(200, 150))["ok"] is True
    r = tc.post("/api/v2/export-d3/svg", json={"stl_path": stl})
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNSUPPORTED_FORMAT"


def test_api_native_exports_end_to_end(api_env):
    tc = api_env["tc"]
    step = str(api_env["step"])

    # --- scad ---
    payload = {"shape": "mounting_plate", "params": {"plate_length": 100, "plate_width": 60, "thickness": 8, "hole_diameter": 6, "margin": 12}, "part_name": "mount_plate"}
    r = tc.post("/api/v2/export-d3/scad", json=payload)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/plain")
    assert r.headers["content-disposition"] == 'attachment; filename="mount_plate.scad"'
    assert r.headers["x-ais-export-kind"] == "source_script"
    assert r.headers["x-ais-export-cli-verified"] == "false"
    text = r.content.decode("utf-8")
    assert "plate_length = 100;" in text and "// Units: millimeters (mm)" in text
    assert M._scad_structure_check(text)["ok"] is True
    rm = tc.post("/api/v2/export-d3/scad?meta=1", json=payload)
    assert rm.status_code == 200 and rm.json()["cli_verified"] is False and rm.json()["units"] == "mm"

    # --- fcmacro ---
    r = tc.post("/api/v2/export-d3/fcmacro", json={"shape": "cylinder", "params": {"radius": 12, "height": 40}})
    assert r.status_code == 200, r.text
    assert r.headers["content-disposition"] == 'attachment; filename="cylinder.FCMacro"'
    assert r.headers["x-ais-export-cli-verified"] == "false"
    ast.parse(r.content.decode("utf-8"))
    rm = tc.post("/api/v2/export-d3/fcmacro?meta=1", json={"shape": "box", "params": {"length": 50}})
    assert rm.status_code == 200 and rm.json()["structure"]["ok"] is True

    # --- blender-py ---
    r = tc.post("/api/v2/export-d3/blender-py?meta=1", json={"step_path": step, "part_name": "Plate"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["format"] == "blender_py" and j["download"]["filename"] == "plate_40x30x10_blender.zip"
    assert j["checks"]["ast_parse_ok"] is True and j["bundle"]["dry_run"] is True
    r = tc.post("/api/v2/export-d3/blender-py", json={"step_path": step, "mode": "preview"})
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert r.headers["content-disposition"] == 'attachment; filename="plate_40x30x10_blender.zip"'
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    assert "render_scene.py" in zf.namelist() and "scene_manifest.json" in zf.namelist()


# =========================================================================== #
# 12) API：错误路径 / 路径安全 / 诚实降级
# =========================================================================== #
def _assert_api_error(resp, status: int, code: str):
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert body["ok"] is False
    assert body["error"]["code"] == code, body
    return body


def test_api_error_paths_and_path_safety(api_env):
    tc = api_env["tc"]
    step = str(api_env["step"])

    _assert_api_error(tc.post("/api/v2/export-d3/png", json={}), 422, "MISSING_GEOMETRY_INPUT")
    _assert_api_error(
        tc.post("/api/v2/export-d3/png", json={"step_path": step, "fixture": "P01"}), 422, "INVALID_REQUEST"
    )
    _assert_api_error(
        tc.post("/api/v2/export-d3/png", json={"project_id": "x"}), 422, "INVALID_PROJECT_REFERENCE"
    )
    _assert_api_error(tc.post("/api/v2/export-d3/png", json={"fixture": "P99"}), 404, "FIXTURE_NOT_FOUND")
    _assert_api_error(tc.post("/api/v2/export-d3/png", json={"project_id": "../evil", "version": 1}), 422, "INVALID_PROJECT_REFERENCE")
    # 本测试 app 未注入 project store → 诚实 503 STORE_UNAVAILABLE；404 PROJECT_NOT_FOUND 在挂到主应用（有 store）的用例里验证
    _assert_api_error(tc.post("/api/v2/export-d3/svg", json={"project_id": "nope", "version": 1}), 503, "STORE_UNAVAILABLE")

    # 路径穿越 / 白名单外 / 控制字符
    body = _assert_api_error(
        tc.post("/api/v2/export-d3/png", json={"step_path": str(api_env["allowed"]) + "/../outside.step"}), 400, "PATH_TRAVERSAL_DETECTED"
    )
    assert str(api_env["allowed"]) not in body["error"]["message"]
    body = _assert_api_error(tc.post("/api/v2/export-d3/png", json={"step_path": str(api_env["outside"])}), 403, "PATH_NOT_ALLOWED")
    assert str(api_env["outside"]) not in body["error"]["message"]
    _assert_api_error(tc.post("/api/v2/export-d3/png", json={"step_path": "/etc/passwd"}), 403, "PATH_NOT_ALLOWED")
    _assert_api_error(tc.post("/api/v2/export-d3/png", json={"step_path": "relative.step"}), 400, "INVALID_PATH")

    # 坏文件 / 错格式
    _assert_api_error(tc.post("/api/v2/export-d3/png", json={"step_path": str(api_env["allowed"] / "garbage.step")}), 422, "GEOMETRY_LOAD_FAILED")
    _assert_api_error(tc.post("/api/v2/export-d3/png", json={"stl_path": str(api_env["allowed"] / "empty.stl")}), 422, "EMPTY_FILE")
    _assert_api_error(tc.post("/api/v2/export-d3/png", json={"step_path": str(api_env["allowed"] / "note.txt")}), 422, "UNSUPPORTED_FORMAT")

    # 字段/参数错用
    _assert_api_error(tc.post("/api/v2/export-d3/scad", json={}), 422, "MISSING_NATIVE_INPUT")
    _assert_api_error(tc.post("/api/v2/export-d3/scad", json={"shape": "box", "params": {"length": "1; cube(9)"}}), 422, "INVALID_PARAMS")
    _assert_api_error(tc.post("/api/v2/export-d3/scad", json={"shape": "box", "step_path": step}), 422, "INVALID_REQUEST")
    _assert_api_error(tc.post("/api/v2/export-d3/fcmacro", json={"shape": "nope"}), 422, "INVALID_PARAMS")
    _assert_api_error(tc.post("/api/v2/export-d3/png", json={"step_path": step, "shape": "box"}), 422, "INVALID_REQUEST")
    _assert_api_error(tc.post("/api/v2/export-d3/png", json={"step_path": step, "width": 20}), 422, "INVALID_PARAMETER")
    _assert_api_error(tc.post("/api/v2/export-d3/png", json={"step_path": step, "jpeg_quality": 80}), 422, "INVALID_PARAMETER")
    _assert_api_error(tc.post("/api/v2/export-d3/jpg", json={"step_path": step, "jpeg_quality": 99}), 422, "INVALID_PARAMETER")
    _assert_api_error(tc.post("/api/v2/export-d3/svg", json={"step_path": step, "projection": "top"}), 422, "INVALID_PARAMETER")
    _assert_api_error(tc.post("/api/v2/export-d3/svg", json={"step_path": step, "date": "2027/01/01"}), 422, "INVALID_PARAMETER")
    _assert_api_error(tc.post("/api/v2/export-d3/pdf", json={"step_path": step, "page": "A3"}), 422, "INVALID_PARAMETER")
    _assert_api_error(tc.post("/api/v2/export-d3/blender-py", json={"step_path": step, "mode": "fast"}), 422, "INVALID_PARAMETER")
    _assert_api_error(tc.post("/api/v2/export-d3/png", json={"step_path": step, "blender_material": "steel"}), 422, "INVALID_PARAMETER")

    # 错误响应不泄露允许目录路径
    r = tc.post("/api/v2/export-d3/png", json={"step_path": str(api_env["allowed"] / "garbage.step")})
    assert str(api_env["allowed"]) not in r.text


def test_backends_missing_fail_closed(api_env, monkeypatch):
    tc = api_env["tc"]
    step = str(api_env["step"])

    # Pillow 缺失 → 503 MEDIA_BACKEND_UNAVAILABLE（PNG/JPG/PDF 全部 fail-closed）
    monkeypatch.setattr(M, "_pillow_available", lambda: False)
    r = tc.post("/api/v2/export-d3/png", json={"step_path": step})
    body = _assert_api_error(r, 503, "MEDIA_BACKEND_UNAVAILABLE")
    assert "pillow_unavailable" in body["error"]["reasons"]
    r = tc.post("/api/v2/export-d3/jpg", json={"step_path": step})
    assert r.status_code == 503 and r.json()["error"]["code"] == "MEDIA_BACKEND_UNAVAILABLE"
    r = tc.post("/api/v2/export-d3/pdf", json={"step_path": step})
    assert r.status_code == 503 and r.json()["error"]["code"] == "PDF_BACKEND_UNAVAILABLE"
    # 能力面板同步谈实降级（通过 monkeypatch probe_environment）
    env = M.probe_environment()
    env["pillow"] = {"available": False, "version": None}
    monkeypatch.setattr(M, "probe_environment", lambda: env)
    doc = tc.get("/api/v2/export-d3/capabilities").json()
    assert doc["format_index"]["png"]["available"] is False
    assert doc["format_index"]["png"]["reasons"] == ["pillow_unavailable"]
    monkeypatch.undo()

    # reportlab 缺失 → PDF 503 PDF_BACKEND_UNAVAILABLE，但 PNG 仍可用（若 Pillow 存在）
    monkeypatch.setattr(M, "_reportlab_available", lambda: False)
    r = tc.post("/api/v2/export-d3/pdf", json={"step_path": step})
    body = _assert_api_error(r, 503, "PDF_BACKEND_UNAVAILABLE")
    assert "reportlab_unavailable" in body["error"]["reasons"]
    if _have_pillow():
        r = tc.post("/api/v2/export-d3/png", json={"step_path": step, "width": 200, "height": 150, "supersample": 1})
        assert r.status_code == 200
    r = tc.get("/api/v2/export-d3/capabilities").json()
    assert r["format_index"]["pdf"]["available"] is False
    assert "reportlab_unavailable" in r["format_index"]["pdf"]["reasons"]
    monkeypatch.undo()


def test_api_fixture_and_project_version_sources(tmp_path, part_runs):
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    app = create_app(settings=settings, enable_live_vlm=False)
    app.include_router(build_export_d3_router())
    app.state.export_allowed_roots = [tmp_path]
    tc = TestClient(app)

    run1 = part_runs["P01"]
    store = app.state.store
    store.create_project("D3 export test", project_id="d3-demo")
    store.save_version(
        "d3-demo",
        1,
        spec=load_spec("P01"),
        script=load_script("P01"),
        artifacts={"step": run1.build["step_path"], "stl": run1.build["stl_path"]},
        measure=run1.measurement,
        checks=run1.checks,
    )
    store.save_version(
        "d3-demo", 2, spec=load_spec("P01"), script=load_script("P01"), artifacts={"stl": run1.build["stl_path"]}
    )

    # 已建版本 v1（STEP）：svg / png / jpg / pdf / blender-py 全部真导出
    r = tc.post("/api/v2/export-d3/png?meta=1", json={"project_id": "d3-demo", "version": 1, "width": 240, "height": 180, "supersample": 1})
    assert r.status_code == 200, r.text[:400]
    j = r.json()
    assert j["source"]["format"] == "step"
    assert j["download"]["filename"] == "d3-demo_v1_part.png"
    assert j["bbox_mm"] == pytest.approx([100.0, 60.0, 8.0], abs=0.15)

    r = tc.post("/api/v2/export-d3/svg", json={"project_id": "d3-demo", "version": 1, "part_name": "P01"})
    assert r.status_code == 200 and M.verify_svg_bytes(r.content)["ok"] is True
    assert r.headers["content-disposition"] == 'attachment; filename="d3-demo_v1_part.svg"'

    r = tc.post("/api/v2/export-d3/blender-py?meta=1", json={"project_id": "d3-demo", "version": 1})
    assert r.status_code == 200 and r.json()["checks"]["ast_parse_ok"] is True
    assert r.json()["download"]["filename"] == "d3-demo_v1_part_blender.zip"

    # v2 只有 STL：png 可导；svg 明确 422
    r = tc.post("/api/v2/export-d3/png", json={"project_id": "d3-demo", "version": 2, "width": 240, "height": 180, "supersample": 1})
    assert r.status_code == 200, r.text[:400]
    _assert_api_error(tc.post("/api/v2/export-d3/svg", json={"project_id": "d3-demo", "version": 2}), 422, "UNSUPPORTED_FORMAT")
    _assert_api_error(tc.post("/api/v2/export-d3/png", json={"project_id": "d3-demo", "version": 99}), 404, "VERSION_NOT_FOUND")
    _assert_api_error(tc.post("/api/v2/export-d3/svg", json={"project_id": "nope", "version": 1}), 404, "PROJECT_NOT_FOUND")

    # 受控夹具 P01：沙箱真建 STEP 后导出真实 PNG
    r = tc.post("/api/v2/export-d3/png?meta=1", json={"fixture": "P01", "width": 240, "height": 180, "supersample": 1})
    assert r.status_code == 200, r.text[:400]
    j = r.json()
    assert j["download"]["filename"] == "fixture_P01.png"
    assert j["bbox_mm"] == pytest.approx([100.0, 60.0, 8.0], abs=0.15)


# =========================================================================== #
# 13) 守卫：零新依赖 / 零外呼 / 零本机路径 / 受保护文件 0 字节
# =========================================================================== #
def test_no_new_dependencies_ast_and_no_network(box_geom, monkeypatch):
    allowed_top = {
        "__future__", "ast", "datetime", "hashlib", "importlib", "io", "json", "math", "os", "re", "shutil", "socket",
        "struct", "subprocess", "sys", "tempfile", "zipfile", "dataclasses", "pathlib", "typing", "xml",
        "numpy", "PIL", "reportlab", "pypdf", "fastapi", "pydantic", "pytest", "build123d", "conftest", "ais",
    }
    for path in NEW_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
        extra = mods - allowed_top
        assert not extra, f"{path.name} added unexpected imports: {sorted(extra)}"
    # ais 新模块不得 import 任何网络客户端
    for path in NEW_FILES[:3]:
        text = path.read_text(encoding="utf-8")
        for forbidden in ("import requests", "import urllib", "import httpx", "http.client", "import socket"):
            assert forbidden not in text, f"{path.name} contains {forbidden}"

    # socket 拦截：全部导出路径 0 次外呼（含 capabilities 探测）
    real_connect = socket.socket.connect

    def _blocked(self, *args, **kwargs):  # noqa: ANN001
        raise AssertionError("network call attempted during D3 export")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    try:
        M.probe_capabilities()
        M.export_png_from_source(box_geom["step"], width=160, height=120, supersample=1)
        M.export_jpg_from_source(box_geom["step"], width=160, height=120, supersample=1)
        if _have_reportlab():
            M.export_pdf_from_source(box_geom["step"], width=160, height=120, supersample=1)
        M.export_svg_from_step(box_geom["step"], date="2027-01-01")
        M.export_scad("box", {"length": 20})
        M.export_fcmacro("box", {"length": 20})
        M.export_blender_py_bundle(box_geom["step"], stem="plate")
    finally:
        monkeypatch.setattr(socket.socket, "connect", real_connect)
    assert socket.socket.connect is real_connect


def test_deterministic_outputs_across_formats(box_geom):
    _require_reportlab()
    step = box_geom["step"]
    calls = [
        lambda: M.export_svg_from_step(step, part_name="Plate", date="2027-01-01").data,
        lambda: M.export_png_from_source(step, width=200, height=150, supersample=1).data,
        lambda: M.export_jpg_from_source(step, width=200, height=150, supersample=1).data,
        lambda: M.export_pdf_from_source(step, part_name="Plate", width=200, height=150, supersample=1, date_text="2027-01-02").data,
        lambda: M.export_scad("box", {"length": 20}).data,
        lambda: M.export_fcmacro("box", {"length": 20}).data,
        lambda: M.export_blender_py_bundle(step, stem="plate").data,
    ]
    for i, call in enumerate(calls):
        assert call() == call(), f"format #{i} output is not byte-deterministic"


def test_protected_files_and_server_py_zero_byte_diff():
    try:
        which = subprocess.run(["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20)
    except Exception:  # pragma: no cover
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")
    protected = [*PROTECTED]
    diff = subprocess.run(["git", "diff", "--numstat", BASE_COMMIT, "--", *protected], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"protected files changed vs base: {diff.stdout}"
    changed = subprocess.run(["git", "status", "--porcelain", "--", *protected], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
    assert changed.returncode == 0
    assert changed.stdout.strip() == "", f"protected files touched: {changed.stdout}"
    # 统一挂载 D 系列棒：ais/server.py 单列为「只增不删、最多 +12 行」（D2/D3/D4/D7 各 3 行）
    server_diff = subprocess.run(["git", "diff", "--numstat", BASE_COMMIT, "--", "ais/server.py"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
    assert server_diff.returncode == 0, server_diff.stderr
    if server_diff.stdout.strip():
        added_s, deleted_s, _rest = server_diff.stdout.strip().split("\t", 2)
        assert int(deleted_s) == 0, f"ais/server.py deleted lines vs base: {server_diff.stdout}"
        assert int(added_s) <= 12, f"ais/server.py added more than the allowed 12 mount lines (D2~D7): {server_diff.stdout}"
    # pyproject.toml 在受保护 11 文件内，零字节改动即零新依赖
    assert (REPO_ROOT / "pyproject.toml").stat().st_size > 0
    assert (REPO_ROOT / "ais" / "assembly" / "drawing_svg.py").stat().st_size > 0
    assert (REPO_ROOT / "ais" / "server.py").stat().st_size > 0


def test_new_files_have_no_local_paths_or_secrets_and_progress_line():
    forbidden = [
        "/work" + "space",
        "." + "scratch",
        "/Us" + "ers/",
        "C:" + "\\",
        "sk-" + "live",
        "ghp" + "_",
        "github_" + "pat_",
        "/ho" + "me/",
        "/ro" + "ot/",
    ]
    for f in NEW_FILES:
        text = f.read_text(encoding="utf-8")
        for bad in forbidden:
            assert bad not in text, f"{f.name} contains forbidden local path/secret marker: {bad!r}"
    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    d3_line = next((ln for ln in progress if "D3：导出补齐" in ln and "feat/d3-export-bundle-formats" in ln), "")
    assert d3_line, "docs/PROGRESS.md 顶部缺少 D3 导出补齐记录行"
    for bad in forbidden:
        assert bad not in d3_line, f"PROGRESS D3 line contains forbidden marker: {bad!r}"
    # 相对顺序（按神里绫华 #632/#635 同口径最小放宽）：允许更新的条目（如 D4）排在 D3 上面，
    # 但 D3 行仍须高于 D2（且 D2 紧随 D3），D1 行仍须高于 统一挂载 / C7（D1 自身守卫已按 #635 同步放宽）。
    idx_status = next(i for i, ln in enumerate(progress) if ln.startswith("## 当前状态"))
    bullets = [ln for ln in progress[idx_status + 1 :] if ln.startswith("- **")]
    d3_index = next((i for i, ln in enumerate(bullets) if "D3：导出补齐" in ln), -1)
    d2_index = next((i for i, ln in enumerate(bullets) if "D2：提示词工程" in ln), -1)
    assert d3_index >= 0, "D3 line missing from 当前状态 bullets"
    assert d2_index == d3_index + 1, "D2 line must immediately follow the D3 line"
    d1_index = next((i for i, ln in enumerate(bullets) if "D1：3D 查看器补齐" in ln), -1)
    mount_index = next((i for i, ln in enumerate(bullets) if "统一挂载 C6+C7" in ln), -1)
    c7_index = next((i for i, ln in enumerate(bullets) if "feat/c7-connector-and-cloud-pipeline" in ln), -1)
    assert d1_index >= 0 and mount_index >= 0 and c7_index >= 0, "PROGRESS.md missing D1 / 统一挂载 / C7 lines"
    assert d1_index < mount_index and d1_index < c7_index, (
        f"D1 line must stay above 统一挂载 / C7: d1={d1_index}, mount={mount_index}, c7={c7_index}"
    )
    assert "MOUNTED_IN_SERVER = False" in d3_line, "D3 PROGRESS line must keep MOUNTED_IN_SERVER = False pending unified mount"
