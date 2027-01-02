"""D4 工程文档补齐（模块 K）契约单测：5 项确定性文档生成 + 独立 API + 守卫。

覆盖：
  1. 剖视图 SVG：真实 STEP 平面切割封闭断面环、45° 剖面线（角度 / even-odd 挖空 / 端点落界）、
     粗实线外轮廓、对称中心线与孔中心十字、``A-A 剖视图（比例 / 偏移 mm / 断面积估算 mm²）``
     标注与实测总宽高尺寸；P01（4 孔）/ P02（L 形 X 向 + Y 向贯穿孔开口）/ P03（Ø40 中心孔 +
     6×Ø10 螺栓孔）断面积与真实面积互相核对；XML 解析回读。
  2. 局部放大图 SVG：主视图 HLR 投影与剖视图断面两种源几何；圆盘数学裁剪（所有路径点严格落在
     放大圆框内）；放大圆框 + 点划中心线 + 虚线引出标注 ``I (2:1)`` / ``II (4:1)``；真实尺寸标注
     （图面长度 = 真实值 × 放大倍数，data-* 实测）；页幅自动升级与 ``DETAIL_TOO_LARGE``。
  3. 装配说明 Markdown：真实 ``check_interference`` + ``build_bom`` + 可选公差链；BOM 表格 /
     装配顺序与步骤 / 紧固件提醒 / 干涉摘要 / 验收要点 / 安全提示；干涉、贴合接触、clear、
     unavailable（缺几何诚实不通过）与公差链通过/未提供全部实测；确定性 SHA-256。
  4. 设计说明书 Markdown：意图 / PartSpec 参数表 / 包围盒/体积/质量 / 知识库机检摘要
     （通过/警告/严重/缺输入）/ 可选成本估算（非报价）/ 解析应力参考（非 3D FEA）/ 变更 /
     局限性；spec-only 诚实 unavailable；触发 critical/warn 场景。
  5. 加工建议 Markdown + JSON：FDM / CNC / 钣金；与 ``knowledge_base.check_metrics`` 联动；
     每条含「离线经验参考值，实际以车间工艺卡/试件为准」；JSON 解析回读；触发告警与缺输入；
     确定性。
  6. 错误处理：空输入、非法轴/偏移越界/比例溢出/圆内无几何/缺文件/坏 STEP/坏材料/坏工艺/
     非法负载工况/非法公差链等全部结构化 ``DocsGenError``。
  7. 独立 API TestClient 全闭环：GET capabilities + 5 个 POST（JSON 与下载附件）、受控夹具
     ``fixture=P01`` 沙箱真建、路径安全（穿越 / 控制字符 / 相对路径 / 白名单外 / 符号链接逃逸 /
     空文件 / 错误后缀 / 无白名单），错误信封不回显本机路径。
  8. 守卫：11 个受保护文件相对基线 ``e343214…``（原基线 ``f5b1f1a…``）严格 0 字节；
     ``ais/server.py`` 单列只增不删 ≤ +12 行（统一挂载 D 系列）；零新依赖
     AST；零外呼（socket 拦截）；新增文件零本机路径/密钥；``docs/PROGRESS.md`` D4 行位于 D3 → D2 → D1 → 统一挂载… 之上
     （D5 rebase 时按 #635 同口径最小放宽为相对顺序，允许更新的 D5 排在 D4 之上）；``ais/api_docs_gen.MOUNTED_IN_SERVER is True`` 且 ``server.py`` 已 include。
"""

from __future__ import annotations

import ast
import copy
import math
import re
import shutil
import socket
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import build123d as bd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ais.docs_gen import (
    DocsGenError,
    generate_assembly_guide,
    generate_design_report,
    generate_detail_view_svg,
    generate_dfm_advice,
    generate_section_view_svg,
)
from ais.engineering.knowledge_base import check_metrics

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMMIT = "e34321492428c616e852659339282e9f4c5c28e3"  # 原基线（D4 开发期）：f5b1f1aa825efb1055d06d4720fcf8c85f280341
SVG_NS = "http://www.w3.org/2000/svg"
NS = "{" + SVG_NS + "}"
DATE = "2027-01-02"

PROTECTED_11 = [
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
    REPO_ROOT / "ais" / "docs_gen" / "__init__.py",
    REPO_ROOT / "ais" / "docs_gen" / "errors.py",
    REPO_ROOT / "ais" / "docs_gen" / "common.py",
    REPO_ROOT / "ais" / "docs_gen" / "section_view.py",
    REPO_ROOT / "ais" / "docs_gen" / "detail_view.py",
    REPO_ROOT / "ais" / "docs_gen" / "assembly_guide.py",
    REPO_ROOT / "ais" / "docs_gen" / "design_report.py",
    REPO_ROOT / "ais" / "docs_gen" / "dfm_advice.py",
    REPO_ROOT / "ais" / "api_docs_gen.py",
    Path(__file__).resolve(),
]

DFM_NOTE = "离线经验参考值，实际以车间工艺卡/试件为准"


# --------------------------------------------------------------------------- #
# Helpers / fixtures
# --------------------------------------------------------------------------- #
def _load_spec(name: str) -> dict[str, Any]:
    import json

    return json.loads((REPO_ROOT / "tests" / "parts" / f"{name}.json").read_text(encoding="utf-8"))


def _nums(d: str) -> list[float]:
    return [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", d)]


def _path_points(d: str) -> list[tuple[float, float]]:
    vals = _nums(d)
    return list(zip(vals[0::2], vals[1::2]))


def _point_in_even_odd(x: float, y: float, loops: list[list[tuple[float, float]]]) -> bool:
    inside = False
    for pts in loops:
        n = len(pts)
        for i in range(n):
            x1, y1 = pts[i]
            x2, y2 = pts[(i + 1) % n]
            if (y1 > y) != (y2 > y):
                xi = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
                if x < xi:
                    inside = not inside
    return inside


def _dist_point_segment(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    ll = dx * dx + dy * dy
    t = 0.0 if ll == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / ll))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _dist_to_boundary(px: float, py: float, loops: list[list[tuple[float, float]]]) -> float:
    best = float("inf")
    for pts in loops:
        n = len(pts)
        for i in range(n):
            x1, y1 = pts[i]
            x2, y2 = pts[(i + 1) % n]
            best = min(best, _dist_point_segment(px, py, x1, y1, x2, y2))
    return best


def _parse_svg(svg_text: str) -> ET.Element:
    root = ET.fromstring(svg_text)
    assert root.tag == NS + "svg"
    assert root.attrib.get("viewBox"), "svg must carry a viewBox"
    return root


@pytest.fixture(scope="module")
def p_steps(part_runs, tmp_path_factory):
    out: dict[str, Any] = {}
    for name in ("P01", "P02", "P03"):
        sp = Path(part_runs[name].build["step_path"])
        assert sp.is_file(), f"fixture {name} STEP missing"
        out[name] = str(sp)
    d = tmp_path_factory.mktemp("d4-docs-extra")
    bd.export_step(bd.Box(6, 6, 10), str(d / "bolt.step"))
    bd.export_step(bd.Box(40, 30, 10), str(d / "block.step"))
    bd.export_stl(bd.Box(40, 30, 10), str(d / "block.stl"))
    out["bolt"] = str(d / "bolt.step")
    out["block_step"] = str(d / "block.step")
    out["block_stl"] = str(d / "block.stl")
    out["dir"] = d
    return out


@pytest.fixture(scope="module")
def api_env(tmp_path_factory, p_steps):
    from ais.sandbox import SandboxConfig

    base = tmp_path_factory.mktemp("d4-docs-api")
    allowed = base / "allowed"
    allowed.mkdir()
    shutil.copy(p_steps["P01"], allowed / "p01.step")
    shutil.copy(p_steps["P02"], allowed / "p02.step")
    shutil.copy(p_steps["bolt"], allowed / "bolt.step")
    sbx = base / "sbx"
    sbx.mkdir()
    app = FastAPI()
    from ais.api_docs_gen import build_docs_gen_router

    app.include_router(build_docs_gen_router())
    app.state.docs_allowed_roots = [allowed]
    app.state.sandbox_config = SandboxConfig(wall_seconds=60.0, cpu_seconds=40, workdir_root=str(sbx))
    return {
        "app": app,
        "tc": TestClient(app),
        "allowed": allowed,
        "base": base,
        "p01": allowed / "p01.step",
        "p02": allowed / "p02.step",
        "bolt": allowed / "bolt.step",
    }


# =========================================================================== #
# 1) 剖视图 SVG
# =========================================================================== #
def test_section_view_p01_z4_structure_xml_and_hatch(p_steps):
    r = generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=4, part_name="带孔安装板", date=DATE)
    assert r["ok"] is True and r["module"] == "docs_gen_section_view"
    assert r["svg_sha256"] == __import__("hashlib").sha256(r["svg"].encode("utf-8")).hexdigest()
    assert r["svg_bytes"] == len(r["svg"].encode("utf-8"))
    sec = r["section"]
    assert sec["axis"] == "z" and sec["offset_mm"] == 4.0
    assert sec["loop_count"] == 5 and sec["outer_loop_count"] == 1 and sec["inner_loop_count"] == 4
    assert sec["width_mm"] == pytest.approx(100.0, abs=1e-6)
    assert sec["height_mm"] == pytest.approx(60.0, abs=1e-6)
    # real OCCT area: 100*60 - 4 fillet corners (25 - pi*25/4) - 4 * pi*3^2
    expected = 6000.0 - 4.0 * (25.0 - math.pi * 25.0 / 4.0) - 4.0 * math.pi * 9.0
    assert sec["exact_area_mm2"] == pytest.approx(expected, rel=1e-4)
    assert sec["polygon_area_mm2"] == pytest.approx(sec["exact_area_mm2"], rel=0.005)
    assert sec["area_mm2"] == sec["polygon_area_mm2"]
    inner_loops = [lp for lp in sec["loops"] if lp["role"] == "inner"]
    assert len(inner_loops) == 4
    for lp in inner_loops:
        assert lp["circle_radius_mm"] == pytest.approx(3.0, abs=0.01)
        assert lp["area_mm2"] == pytest.approx(math.pi * 9.0, rel=0.005)
    centers = sorted((round(lp["center_mm"][0], 2), round(lp["center_mm"][1], 2)) for lp in inner_loops)
    assert centers == [(-40.0, -20.0), (-40.0, 20.0), (40.0, -20.0), (40.0, 20.0)]

    root = _parse_svg(r["svg"])
    assert root.attrib["width"].endswith("mm") and root.attrib["height"].endswith("mm")
    # outlines
    outlines = [p for p in root.iter(NS + "path") if p.attrib.get("class") == "section-outline"]
    assert len(outlines) == 5
    roles = sorted(p.attrib.get("data-role") for p in outlines)
    assert roles == ["inner"] * 4 + ["outer"]
    loops = []
    for p in outlines:
        assert p.attrib["d"].strip().endswith("Z")
        pts = _path_points(p.attrib["d"])
        assert len(pts) >= 3
        loops.append(pts)
    # hatch: 45°, inside even-odd region (holes cut out), endpoints on boundary
    hatch = [ln for ln in root.iter(NS + "line") if ln.attrib.get("class") == "hatch"]
    assert len(hatch) >= 50 and len(hatch) == sec["hatch_segment_count"]
    for ln in hatch:
        x1, y1, x2, y2 = (float(ln.attrib[k]) for k in ("x1", "y1", "x2", "y2"))
        assert abs(abs(x2 - x1) - abs(y2 - y1)) <= 0.01, "hatch lines must be 45°"
        mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        assert _point_in_even_odd(mx, my, loops), "hatch midpoint must lie in cut material"
        assert _dist_to_boundary(x1, y1, loops) <= 0.05
        assert _dist_to_boundary(x2, y2, loops) <= 0.05
    # no hatch midpoint inside any hole circle (sanity of even-odd cutouts)
    for ln in hatch[:40]:
        mx = (float(ln.attrib["x1"]) + float(ln.attrib["x2"])) / 2.0
        my = (float(ln.attrib["y1"]) + float(ln.attrib["y2"])) / 2.0
        assert _point_in_even_odd(mx, my, loops)
    # centerlines: 2 symmetry + 4 circles × 2 crosshairs
    cls = [ln for ln in root.iter(NS + "line") if ln.attrib.get("class") == "centerline"]
    sym = [ln for ln in cls if ln.attrib.get("data-role", "").startswith("centerline-symmetry")]
    circ = [ln for ln in cls if ln.attrib.get("data-role", "").startswith("centerline-circle")]
    assert len(sym) == 2 and len(circ) == 8
    # label + dimensions
    label = next(t for t in root.iter(NS + "text") if t.attrib.get("id") == "section-label")
    text = "".join(label.itertext())
    assert "A-A 剖视图" in text and "比例 2.5:1" in text and "偏移 Z = 4 mm" in text
    assert "断面积估算" in text and "mm²" in text
    assert f"{sec['polygon_area_mm2']:.2f}" in text
    dim_texts = {t.attrib.get("data-dim"): "".join(t.itertext()) for t in root.iter(NS + "text") if t.attrib.get("class") == "dim-text"}
    assert dim_texts["width"] == "100" and dim_texts["height"] == "60"
    # style: thick outline + 45° hatch present in CSS
    style = "".join(next(s for s in root.iter(NS + "style")).itertext())
    assert ".section-outline" in style and "stroke-width: 0.55" in style
    assert "@" not in r["svg"] and "NaN" not in r["svg"]


def test_section_view_p03_and_p02_real_areas(p_steps):
    r3 = generate_section_view_svg(p_steps["P03"], axis="z", offset_mm=6, part_name="圆形法兰", date=DATE)
    s3 = r3["section"]
    assert s3["loop_count"] == 8 and s3["outer_loop_count"] == 1 and s3["inner_loop_count"] == 7
    assert s3["exact_area_mm2"] == pytest.approx(math.pi * (60.0**2 - 20.0**2 - 6 * 5.0**2), rel=1e-5)
    assert s3["polygon_area_mm2"] == pytest.approx(s3["exact_area_mm2"], rel=0.005)
    circles = [lp for lp in s3["loops"] if lp["circle_radius_mm"] is not None]
    assert len(circles) == 8  # outer Ø120 + bore Ø40 + 6 bolt Ø10
    radii = sorted(round(lp["circle_radius_mm"], 2) for lp in circles)
    assert radii == [5.0] * 6 + [20.0, 60.0]
    assert s3["scale_label"] == "1:1"
    dims = {t.attrib.get("data-dim"): "".join(t.itertext()) for t in _parse_svg(r3["svg"]).iter(NS + "text") if t.attrib.get("class") == "dim-text"}
    assert dims["width"] == "120" and dims["height"] == "120"

    r2x = generate_section_view_svg(p_steps["P02"], axis="x", offset_mm=0, part_name="L 形支架", date=DATE)
    sx = r2x["section"]
    assert sx["loop_count"] == 1 and sx["exact_area_mm2"] == pytest.approx(50.0 * 8.0 + 8.0 * 52.0, rel=1e-5)
    assert sx["width_mm"] == pytest.approx(50.0) and sx["height_mm"] == pytest.approx(60.0)
    assert "偏移 X = 0 mm" in sx["label_text"]

    r2y = generate_section_view_svg(p_steps["P02"], axis="y", offset_mm=25, part_name="L 形支架", date=DATE)
    sy = r2y["section"]
    # base plate 80×8 with two Ø5 holes on the cut plane → 3 open notch regions
    assert sy["loop_count"] == 3 and sy["outer_loop_count"] == 3 and sy["inner_loop_count"] == 0
    assert sy["exact_area_mm2"] == pytest.approx(560.0, rel=1e-5)
    assert sy["polygon_area_mm2"] == pytest.approx(560.0, rel=1e-5)
    assert "偏移 Y = 25 mm" in sy["label_text"]


def test_section_view_determinism_scale_page_and_errors(p_steps, tmp_path):
    a = generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=4, date=DATE)
    b = generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=4, date=DATE)
    assert a["svg_sha256"] == b["svg_sha256"] and a["svg"] == b["svg"]
    # explicit scale
    r1 = generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=4, scale=1.0, date=DATE)
    assert r1["section"]["scale_label"] == "1:1" and r1["section"]["scale"] == 1.0
    r3 = generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=4, page="A3", date=DATE)
    assert r3["section"]["page"] == "A3" and r3["section"]["page_mm"] == [420.0, 297.0]

    with pytest.raises(DocsGenError) as e:
        generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=4, scale=20.0)
    assert e.value.code == "SCALE_CONTENT_OVERFLOW"
    with pytest.raises(DocsGenError) as e:
        generate_section_view_svg(p_steps["P01"], axis="w", offset_mm=0)
    assert e.value.code == "INVALID_AXIS" and e.value.details["allowed"] == ["x", "y", "z"]
    with pytest.raises(DocsGenError) as e:
        generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=99.0)
    assert e.value.code == "SECTION_OFFSET_OUT_OF_RANGE"
    assert e.value.details["available_range_mm"] == pytest.approx([0.0, 8.0], abs=1e-3)
    with pytest.raises(DocsGenError) as e:
        generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=float("nan"))
    assert e.value.code == "INVALID_OFFSET"
    with pytest.raises(DocsGenError) as e:
        generate_section_view_svg(p_steps["P01"], axis="z", offset_mm="4")
    assert e.value.code == "INVALID_OFFSET"
    with pytest.raises(DocsGenError) as e:
        generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=-1.0)
    assert e.value.code == "SECTION_OFFSET_OUT_OF_RANGE"
    with pytest.raises(DocsGenError) as e:
        generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=4, scale="big")
    assert e.value.code == "INVALID_SCALE"
    with pytest.raises(DocsGenError) as e:
        generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=4, page="A9")
    assert e.value.code == "INVALID_PAGE"
    with pytest.raises(DocsGenError) as e:
        generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=4, date="02/01/2027")
    assert e.value.code == "INVALID_DATE"
    with pytest.raises(DocsGenError) as e:
        generate_section_view_svg(str(tmp_path / "missing.step"))
    assert e.value.code == "STEP_NOT_FOUND"
    assert str(tmp_path) not in e.value.message
    corrupt = tmp_path / "corrupt.step"
    corrupt.write_text("not a step file\n", encoding="utf-8")
    with pytest.raises(DocsGenError) as e:
        generate_section_view_svg(str(corrupt))
    assert e.value.code == "GEOMETRY_LOAD_FAILED"
    assert str(tmp_path) not in e.value.message
    with pytest.raises(DocsGenError) as e:
        generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=4, section_label="  ")
    assert e.value.code == "INVALID_SECTION_LABEL"


# =========================================================================== #
# 2) 局部放大图 SVG
# =========================================================================== #
def _detail_frame(root: ET.Element) -> tuple[float, float, float]:
    frame = root.find(f'.//{NS}circle[@id="detail-frame"]')
    assert frame is not None
    return float(frame.attrib["cx"]), float(frame.attrib["cy"]), float(frame.attrib["r"])


def _max_radius_of_geometry(root: ET.Element, cx: float, cy: float) -> float:
    maxr = 0.0
    geo = root.find(f'.//{NS}g[@id="detail-geometry"]')
    assert geo is not None
    paths = list(geo.findall(NS + "path"))
    assert paths
    for p in paths:
        pts = _path_points(p.attrib["d"])
        assert len(pts) >= 2
        for x, y in pts:
            maxr = max(maxr, math.hypot(x - cx, y - cy))
    return maxr


def test_detail_view_front_clipping_leader_and_true_dims(p_steps):
    r = generate_detail_view_svg(p_steps["P01"], radius_mm=8, center=[40, 0], magnification=2.0, label="I", view="front", date=DATE)
    assert r["ok"] is True and r["module"] == "docs_gen_detail_view"
    det = r["detail"]
    assert det["label"] == "I" and det["scale_label"] == "2:1" and det["label_text"] == "I (2:1)"
    assert det["center_mm"] == pytest.approx([40.0, 0.0], abs=1e-6)
    assert det["radius_mm"] == 8.0 and det["frame_radius_sheet_mm"] == pytest.approx(16.0)
    assert det["source"]["kind"] == "view" and det["source"]["view"] == "front"
    # clipped geometry extents (real model mm) — hole Ø6 and top/bottom edges clipped by circle
    assert det["dimensions_mm"]["width"] == pytest.approx(2.0 * math.sqrt(64.0 - 16.0), abs=0.01)
    assert det["dimensions_mm"]["height"] == pytest.approx(8.0, abs=1e-6)
    assert det["clipped_path_count"] >= 2
    assert det["page"] == "A4"

    root = _parse_svg(r["svg"])
    cx, cy, rad = _detail_frame(root)
    assert rad == pytest.approx(16.0)
    assert cx == pytest.approx(297.0 / 2.0)
    assert _max_radius_of_geometry(root, cx, cy) <= rad + 0.01
    # clipPath present
    clip = root.find(f".//{NS}clipPath[@id='detail-clip']/{NS}circle")
    assert clip is not None and float(clip.attrib["r"]) == pytest.approx(16.0)
    # dashed leader + label
    leaders = [ln for ln in root.iter(NS + "line") if ln.attrib.get("class") == "leader"]
    assert len(leaders) >= 2
    style = "".join(next(s for s in root.iter(NS + "style")).itertext())
    assert ".leader" in style and "stroke-dasharray" in style
    label = next(t for t in root.iter(NS + "text") if t.attrib.get("id") == "detail-label")
    assert "".join(label.itertext()) == "I (2:1)"
    assert label.attrib["data-label"] == "I" and label.attrib["data-magnification"] == "2:1"
    # true-dimension annotations: drawn span = true value × magnification
    dim_lines = {ln.attrib["data-dim"]: ln.attrib for ln in root.iter(NS + "line") if ln.attrib.get("class") == "dim-line"}
    for key, mult in (("width", 2.0), ("height", 2.0)):
        attrs = dim_lines[key]
        value = float(attrs["data-value-mm"])
        span = float(attrs["data-span-mm"])
        assert value == pytest.approx(det["dimensions_mm"][key], abs=1e-3)
        assert span / value == pytest.approx(mult, abs=1e-3)
        if key == "width":
            assert abs(float(attrs["x2"]) - float(attrs["x1"])) == pytest.approx(span, abs=0.01)
        else:
            assert abs(float(attrs["y2"]) - float(attrs["y1"])) == pytest.approx(span, abs=0.01)
    caption = next(t for t in root.iter(NS + "text") if t.attrib.get("id") == "detail-caption")
    cap_text = "".join(caption.itertext())
    assert "真实尺寸" in cap_text and "半径 8 mm" in cap_text
    # determinism
    r_again = generate_detail_view_svg(p_steps["P01"], radius_mm=8, center=[40, 0], magnification=2.0, label="I", view="front", date=DATE)
    assert r["svg_sha256"] == r_again["svg_sha256"]


def test_detail_view_section_source_magnification_and_page_fit(p_steps):
    # P01 z=4 section: hole Ø6 centered at (40, 20); radius 8 at 4:1 → only hole circle fully inside
    r = generate_detail_view_svg(
        p_steps["P01"], radius_mm=8, center=[40, 20], magnification=4.0, label="II",
        section_axis="z", section_offset_mm=4, date=DATE,
    )
    det = r["detail"]
    assert det["source"]["kind"] == "section" and det["source"]["section_axis"] == "z"
    assert det["scale_label"] == "4:1" and det["label_text"] == "II (4:1)"
    assert det["clipped_path_count"] == 1
    assert det["dimensions_mm"]["width"] == pytest.approx(6.0, abs=0.02)
    assert det["dimensions_mm"]["height"] == pytest.approx(6.0, abs=0.02)
    assert det["frame_radius_sheet_mm"] == pytest.approx(32.0)
    root = _parse_svg(r["svg"])
    cx, cy, rad = _detail_frame(root)
    assert rad == pytest.approx(32.0)
    assert _max_radius_of_geometry(root, cx, cy) <= rad + 0.01
    geo = root.find(f'.//{NS}g[@id="detail-geometry"]')
    path = geo.find(NS + "path")
    assert path.attrib.get("data-closed") == "true"
    dims = {ln.attrib["data-dim"]: ln.attrib for ln in root.iter(NS + "line") if ln.attrib.get("class") == "dim-line"}
    for key in ("width", "height"):
        assert float(dims[key]["data-span-mm"]) / float(dims[key]["data-value-mm"]) == pytest.approx(4.0, abs=1e-3)

    # boundary-crossing clip: center (48, 20) radius 6 → hole arc + outer right edge clipped to circle
    r2 = generate_detail_view_svg(
        p_steps["P01"], radius_mm=6, center=[48, 20], magnification=2.0, label="III",
        section_axis="z", section_offset_mm=4, date=DATE,
    )
    d2 = r2["detail"]
    assert d2["clipped_path_count"] >= 2
    assert d2["clipped_bbox_mm"][0] == pytest.approx(42.3125, abs=0.01)
    assert d2["clipped_bbox_mm"][2] == pytest.approx(50.0, abs=0.01)
    root2 = _parse_svg(r2["svg"])
    cx2, cy2, rad2 = _detail_frame(root2)
    assert rad2 == pytest.approx(12.0)
    assert _max_radius_of_geometry(root2, cx2, cy2) <= rad2 + 0.01

    # auto page upgrade: A4 cannot fit R_sheet=90 (Ø180 + margins) → A3
    r3 = generate_detail_view_svg(
        p_steps["P01"], radius_mm=45, center=[40, 20], magnification=2.0, label="IV",
        section_axis="z", section_offset_mm=4, date=DATE,
    )
    assert r3["detail"]["page"] == "A3" and r3["detail"]["page_mm"] == [420.0, 297.0]
    root3 = _parse_svg(r3["svg"])
    cx3, cy3, rad3 = _detail_frame(root3)
    assert rad3 == pytest.approx(90.0)
    assert _max_radius_of_geometry(root3, cx3, cy3) <= rad3 + 0.01
    # auto center (None) equals bbox centre of source geometry
    r4 = generate_detail_view_svg(p_steps["P01"], radius_mm=45, magnification=1.0, view="top", date=DATE)
    gb = r4["detail"]["geometry_bbox_mm"]
    assert r4["detail"]["center_mm"] == pytest.approx([(gb[0] + gb[2]) / 2.0, (gb[1] + gb[3]) / 2.0], abs=1e-4)


def test_detail_view_errors(p_steps, tmp_path):
    with pytest.raises(DocsGenError) as e:
        generate_detail_view_svg(p_steps["P01"], radius_mm=0)
    assert e.value.code == "INVALID_RADIUS"
    with pytest.raises(DocsGenError) as e:
        generate_detail_view_svg(p_steps["P01"], radius_mm=-3)
    assert e.value.code == "INVALID_RADIUS"
    with pytest.raises(DocsGenError) as e:
        generate_detail_view_svg(p_steps["P01"], radius_mm=8, magnification=0)
    assert e.value.code == "INVALID_SCALE"
    with pytest.raises(DocsGenError) as e:
        generate_detail_view_svg(p_steps["P01"], radius_mm=8, center=[1, 2, 3])
    assert e.value.code == "INVALID_CENTER"
    with pytest.raises(DocsGenError) as e:
        generate_detail_view_svg(p_steps["P01"], radius_mm=8, center=["a", 2])
    assert e.value.code == "INVALID_CENTER"
    with pytest.raises(DocsGenError) as e:
        generate_detail_view_svg(p_steps["P01"], radius_mm=8, center=[500, 500])
    assert e.value.code == "DETAIL_EMPTY"
    assert "geometry_bbox_mm" in e.value.details and "center_mm" in e.value.details
    with pytest.raises(DocsGenError) as e:
        generate_detail_view_svg(p_steps["P01"], radius_mm=8, view="bottom")
    assert e.value.code == "INVALID_VIEW"
    with pytest.raises(DocsGenError) as e:
        generate_detail_view_svg(p_steps["P01"], radius_mm=8, label="  ")
    assert e.value.code == "INVALID_LABEL"
    with pytest.raises(DocsGenError) as e:
        generate_detail_view_svg(p_steps["P01"], radius_mm=200, magnification=4.0)
    assert e.value.code == "DETAIL_TOO_LARGE"
    with pytest.raises(DocsGenError) as e:
        generate_detail_view_svg(p_steps["P01"], radius_mm=8, page="B5")
    assert e.value.code == "INVALID_PAGE"
    with pytest.raises(DocsGenError) as e:
        generate_detail_view_svg(p_steps["P01"], radius_mm=8, section_axis="q")
    assert e.value.code == "INVALID_AXIS"
    with pytest.raises(DocsGenError) as e:
        generate_detail_view_svg(str(tmp_path / "nope.step"), radius_mm=8)
    assert e.value.code == "STEP_NOT_FOUND"


# =========================================================================== #
# 3) 装配说明 Markdown
# =========================================================================== #
def _assembly_parts(p_steps):
    return [
        {
            "part_id": "plate",
            "name": "带孔安装板",
            "part_number": "P01",
            "step_path": p_steps["P01"],
            "material_id": "aluminum_6061_t6",
        },
        {
            "part_id": "bracket",
            "name": "L 形支架",
            "part_number": "P02",
            "step_path": p_steps["P02"],
            "material_id": "aluminum_6061_t6",
            "transform": {"translation": [0.0, 0.0, 8.0], "rotation_deg": [0.0, 0.0, 0.0]},
        },
        {
            "part_id": "bolt",
            "name": "M6 内六角螺栓",
            "step_path": p_steps["bolt"],
            "material_id": "steel_304",
            "quantity": 4,
            "transform": {"translation": [0.0, 0.0, 0.0], "rotation_deg": [0.0, 0.0, 0.0]},
        },
    ]


def test_assembly_guide_markdown_interference_bom_tolerance(p_steps):
    parts = _assembly_parts(p_steps)
    tol = {
        "dimensions": [
            {"name": "A", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.1},
            {"name": "B", "nominal_mm": 5.0, "plus_tol_mm": 0.05, "minus_tol_mm": 0.05, "sign": -1},
        ],
        "target_min_mm": 4.5,
        "target_max_mm": 5.5,
    }
    r = generate_assembly_guide(parts, assembly_name="安装板-支架装配体", tolerance_stack=tol, date=DATE)
    assert r["ok"] is True and r["module"] == "docs_gen_assembly_guide"
    inter, bom, tol_res = r["interference"], r["bom"], r["tolerance_stack"]
    assert tol_res is not None and tol_res["wc_min_mm"] == pytest.approx(4.85)
    assert tol_res["rss_min_mm"] == pytest.approx(4.8881966, abs=1e-4)
    counts = inter["summary"]["counts"]
    # bolt at origin overlaps plate (interference); bracket at z=8 touches plate? plate z0..8, bracket z8..68 → contact
    assert counts["interference"] >= 1
    assert inter["summary"]["result"] == "interference" and inter["summary"]["passed"] is False
    assert bom["status"] == "complete"
    assert bom["total_mass_known_g"] == pytest.approx(126.6936 + 174.56 + 4 * 2.88, rel=1e-3)
    assert r["summary"]["fastener_part_ids"] == ["bolt"]
    assert r["summary"]["base_part_id"] == "bracket"  # largest measured volume
    assert r["summary"]["tolerance_chain_checked"] is True and r["summary"]["tolerance_passed"] is True
    assert r["summary"]["ready_for_acceptance"] is False

    md = r["markdown"]
    assert r["markdown_bytes"] == len(md.encode("utf-8"))
    assert md.startswith("# 装配说明书（Assembly Guide）— 安装板-支架装配体")
    for heading in ("## 1. 零件清单（BOM）", "## 2. 建议装配顺序与步骤", "## 3. 紧固件与配合提醒", "## 4. 干涉与公差链检查结果摘要", "## 5. 验收要点", "## 6. 安全提示"):
        assert heading in md
    # BOM table values match structured BOM
    assert "| 1 | P01 | 带孔安装板 | 6061-T6 铝合金 | 1 | 46923.54 | 100 × 60 × 8 | 126.69 | 126.69 | ok |" in md
    assert f"**{bom['total_mass_known_g']:.2f} g**" in md
    # assembly steps: base → other → fastener → final check
    assert "1. 放置装配基准件 **L 形支架**（`bracket`）" in md
    assert "2. 安装 **带孔安装板**（`plate`）" in md
    assert "3. 紧固件安装 **M6 内六角螺栓**（`bolt`）×4" in md
    assert "4. 总检" in md
    assert "扭矩值按紧固件规格/设计文件，本工具不编造扭矩数值" in md
    # fit reminder from real KB with source note
    assert "fit_iso273_clearance_hole" in md and "fit_printed_mating_clearance" in md
    assert "fit_printed_mating_clearance" in md and "离线经验参考值" in md
    # interference summary real values
    assert f"干涉检查结论：**{inter['summary']['result']}**" in md
    assert f"干涉 {counts['interference']} / 贴合接触 {counts['contact']} / 无干涉 {counts['clear']} / 不可用 {counts['unavailable']}" in md
    assert "overlap_volume_mm3" not in md  # human readable table instead of raw keys
    worst = next(pr for pr in inter["pairs"] if pr["status"] == "interference")
    assert f"{worst['overlap_volume_mm3']:.4f}".rstrip("0").rstrip(".") in md
    # tolerance chain numbers
    assert "4.85" in md and "5.15" in md and "4.8882" in md and "5.1118" in md
    assert "目标判定：WC 通过，RSS 通过" in md
    # acceptance checklist reflects real findings (unresolved interference → unchecked)
    assert f"- [ ] 干涉检查：{counts['interference']} 对干涉未解决" in md
    assert "- [x] BOM 数据完整" in md
    assert "- [x] 公差链目标判定：WC=通过 / RSS=通过" in md
    # safety + determinism
    assert "切断设备电源" in md
    r_again = generate_assembly_guide(parts, assembly_name="安装板-支架装配体", tolerance_stack=tol, date=DATE)
    assert r["markdown_sha256"] == r_again["markdown_sha256"]


def test_assembly_guide_pass_unavailable_and_errors(p_steps):
    clear_parts = [
        {"part_id": "plate", "name": "带孔安装板", "part_number": "P01", "step_path": p_steps["P01"], "material_id": "aluminum_6061_t6"},
        {
            "part_id": "bracket",
            "name": "L 形支架",
            "part_number": "P02",
            "step_path": p_steps["P02"],
            "material_id": "aluminum_6061_t6",
            "transform": {"translation": [0.0, 0.0, 30.0], "rotation_deg": [0.0, 0.0, 0.0]},
        },
    ]
    r = generate_assembly_guide(clear_parts, assembly_name="清晰装配", date=DATE)
    assert r["interference"]["summary"]["result"] == "pass"
    assert r["interference"]["summary"]["passed"] is True
    assert r["summary"]["tolerance_chain_checked"] is False and r["summary"]["tolerance_passed"] is None
    assert r["summary"]["ready_for_acceptance"] is True
    md = r["markdown"]
    assert "0 对干涉" in md and "- [x] 干涉检查" in md
    assert "未提供公差链输入" in md and "公差链未分析" in md
    assert "未在零件名 / 零件号 / 备注中识别到标准紧固件" in md
    assert "全部 1 对零件均判为 clear" in md

    # missing geometry → unavailable, never reported as pass
    bad_parts = [
        {"part_id": "a", "name": "A", "step_path": str(Path(p_steps["dir"]) / "does_not_exist.step")},
        {"part_id": "b", "name": "B", "step_path": p_steps["P01"], "material_id": "aluminum_6061_t6"},
    ]
    r2 = generate_assembly_guide(bad_parts, date=DATE)
    assert r2["interference"]["summary"]["result"] == "incomplete"
    assert r2["interference"]["summary"]["passed"] is False
    assert r2["summary"]["ready_for_acceptance"] is False
    assert "unavailable" in r2["markdown"] and "- [ ] 1 对零件对几何不可用" in r2["markdown"]
    assert r2["bom"]["status"] == "incomplete" and r2["bom"]["incomplete_items_count"] == 1
    assert "- [ ] BOM 不完整" in r2["markdown"]

    with pytest.raises(DocsGenError) as e:
        generate_assembly_guide([])
    assert e.value.code == "EMPTY_PARTS"
    with pytest.raises(DocsGenError) as e:
        generate_assembly_guide(None)  # type: ignore[arg-type]
    assert e.value.code == "EMPTY_PARTS"
    dup = [{"part_id": "a", "name": "A"}, {"part_id": "a", "name": "B"}]
    with pytest.raises(DocsGenError) as e:
        generate_assembly_guide(dup)
    assert e.value.code == "INVALID_PARTS"
    with pytest.raises(DocsGenError) as e:
        generate_assembly_guide(clear_parts, tolerance_stack={"dimensions": []})
    assert e.value.code == "INVALID_TOLERANCE_STACK"
    with pytest.raises(DocsGenError) as e:
        generate_assembly_guide(clear_parts, tolerance_stack={"dimensions": [{"name": "x", "nominal_mm": 1, "plus_tol_mm": -1, "minus_tol_mm": 0}]})
    assert e.value.code == "INVALID_TOLERANCE_STACK"
    with pytest.raises(DocsGenError) as e:
        generate_assembly_guide(clear_parts, tolerance_stack={"oops": 1})
    assert e.value.code == "INVALID_TOLERANCE_STACK"
    with pytest.raises(DocsGenError) as e:
        generate_assembly_guide(clear_parts, assembly_name="  ")
    assert e.value.code == "INVALID_ASSEMBLY_NAME"


# =========================================================================== #
# 4) 设计说明书 Markdown
# =========================================================================== #
def test_design_report_full_p01_with_cost_and_analytical_stress(p_steps):
    spec = _load_spec("P01")
    load_case = {
        "type": "cantilever_end_load",
        "load_n": 100.0,
        "length_mm": 50.0,
        "section": {"type": "rectangle", "b_mm": 10.0, "h_mm": 6.0},
    }
    revisions = [{"version": "v1", "date": "2027-01-01", "author": "小唐12", "description": "初版发布"}]
    r = generate_design_report(
        part_name="带孔安装板",
        part_spec=spec,
        step_path=p_steps["P01"],
        material_id="aluminum_6061_t6",
        process="cnc_milling",
        include_cost=True,
        load_case=load_case,
        revisions=revisions,
        drawing_number="AIS-3D-0001",
        date=DATE,
    )
    assert r["ok"] is True and r["module"] == "docs_gen_design_report"
    rep = r["report"]
    assert rep["geometry"]["status"] == "ok"
    assert rep["geometry"]["bbox_size_mm"] == pytest.approx([100.0, 60.0, 8.0], abs=1e-3)
    assert rep["geometry"]["volume_mm3"] == pytest.approx(46923.5398, rel=1e-4)
    assert rep["geometry"]["holes_count"] == 4 and rep["geometry"]["fillet_count"] == 4
    mass = rep["mass"]
    assert mass["value"] == pytest.approx(126.6936, rel=1e-4)
    # knowledge base summary matches a direct check_metrics call on the same derived metrics
    direct = check_metrics(rep["kb"]["metrics"], categories=["cnc_milling", "assembly_fit"])
    assert rep["kb"]["executed"] is True
    assert rep["kb"]["summary"]["considered"] == direct["summary"]["considered"]
    assert rep["kb"]["summary"]["pass"] == direct["summary"]["pass"]
    assert rep["kb"]["summary"]["triggered"] == direct["summary"]["triggered"]
    assert rep["kb"]["summary"]["missing_input"] == direct["summary"]["missing_input"]
    assert rep["kb"]["summary"]["considered"] == 11
    # cost: parametric estimate, NOT a quote
    assert rep["cost"]["requested"] is True and rep["cost"]["available"] is True
    cost_item = rep["cost"]["item"]
    assert cost_item["details"]["is_estimate"] is True
    assert cost_item["details"]["basis"] == "parametric_reference_model"
    assert "非实时商业报价" in cost_item["details"]["disclaimer"]
    assert cost_item["value"] == pytest.approx(339.4948, rel=1e-3)
    # stress: analytical beam theory, NOT 3D FEA
    assert rep["stress"]["requested"] is True and rep["stress"]["available"] is True
    assert rep["stress"]["is_3d_fea"] is False
    assert rep["stress"]["solver"] == "analytical_beam_theory"
    assert rep["stress"]["results"]["max_stress_mpa"] == pytest.approx(83.3333, rel=1e-4)
    assert rep["stress"]["results"]["max_deflection_mm"] == pytest.approx(0.335967, rel=1e-3)
    assert rep["stress"]["results"]["safety_factor"] == pytest.approx(3.312, rel=1e-3)

    md = r["markdown"]
    assert r["markdown_bytes"] == len(md.encode("utf-8"))
    assert md.startswith("# 设计说明书（Design Report）— 带孔安装板")
    assert "图号：AIS-3D-0001" in md
    assert "6061-T6 铝合金" in md and "CNC 铣削" in md
    for heading in ("## 1. 原始意图与核心尺寸", "## 2. 包围盒 / 体积 / 质量估算", "## 3. 工程规则知识库检查摘要", "## 4. 成本 / 应力参考", "## 5. 变更记录", "## 6. 局限性与声明"):
        assert heading in md
    assert "100×60×8 mm 安装板" in md  # original intent from PartSpec summary
    assert "| length | 100 | mm |" in md
    assert "100 × 60 × 8 mm" in md and "46923.54 mm³" in md and "126.69 g" in md
    assert "通过 **6** / 触发 **0**" in md and "缺输入 5" in md
    assert "订单" not in md  # no fabricated order copy
    assert "非实时商业报价" in md and "339.49 CNY" in md
    assert "analytical_beam_theory" in md and "未执行 3D 有限元" in md and "非 3D FEA" in md
    assert "83.333 MPa" in md and "0.336 mm" in md and "3.312" in md
    assert "| v1 | 2027-01-01 | 小唐12 | 初版发布 |" in md
    assert "本说明书由离线确定性生成器自动生成" in md
    r_again = generate_design_report(
        part_name="带孔安装板", part_spec=spec, step_path=p_steps["P01"], material_id="aluminum_6061_t6",
        process="cnc_milling", include_cost=True, load_case=load_case, revisions=revisions,
        drawing_number="AIS-3D-0001", date=DATE,
    )
    assert r["markdown_sha256"] == r_again["markdown_sha256"]


def test_design_report_spec_only_honest_unavailable_and_kb_hits(p_steps):
    spec = _load_spec("P01")
    r = generate_design_report(part_name="P01-only", part_spec=spec, material_id="pla", process="fdm_3d_print", include_cost=True, date=DATE)
    rep = r["report"]
    assert rep["geometry"]["status"] == "unavailable"
    assert rep["mass"]["status"] == "unavailable"
    assert rep["kb"]["executed"] is True
    assert rep["kb"]["summary"]["categories"] == ["fdm_3d_print", "assembly_fit"]
    assert rep["kb"]["summary"]["missing_input"] >= 8
    assert rep["cost"]["requested"] is True and rep["cost"]["available"] is False
    assert rep["stress"]["requested"] is False and rep["stress"]["available"] is False
    md = r["markdown"]
    assert "**unavailable**" in md
    assert "未执行应力 / 变形计算" in md
    assert "不编造任何价格数字" in md
    assert "100×60×8 mm 安装板" in md  # spec summary still shown

    # thin wall + tiny corner radius + tiny hole → critical/warn/info KB hits
    bad_spec = copy.deepcopy(spec)
    for p in bad_spec["parameters"]:
        if p["name"] == "thickness":
            p["value"] = 0.5
        if p["name"] == "corner_r":
            p["value"] = 0.2
        if p["name"] == "hole_d":
            p["value"] = 0.5
    r2 = generate_design_report(part_name="薄壁件", part_spec=bad_spec, material_id="aluminum_6061_t6", process="cnc_milling", date=DATE)
    kb = r2["report"]["kb"]
    assert kb["summary"]["triggered"] >= 2
    assert kb["summary"]["critical"] >= 1
    hit_ids = kb["summary"]["hit_rule_ids"]
    assert "cnc_min_wall_thickness" in hit_ids
    assert "cnc_internal_corner_radius" in hit_ids
    assert "严重 critical" in r2["markdown"] and "警告 warn" in r2["markdown"]

    # no cost / no stress requested
    r3 = generate_design_report(part_name="带孔安装板", part_spec=spec, step_path=p_steps["P01"], material_id="aluminum_6061_t6", process="cnc_milling", date=DATE)
    assert r3["report"]["cost"]["requested"] is False and r3["report"]["cost"]["available"] is False
    assert r3["report"]["stress"]["requested"] is False
    assert "未请求成本估算" in r3["markdown"]
    assert "未提供标准载荷工况" in r3["markdown"]


def test_design_report_errors(p_steps, tmp_path):
    spec = _load_spec("P01")
    with pytest.raises(DocsGenError) as e:
        generate_design_report(part_name="  ", part_spec=spec)
    assert e.value.code == "INVALID_PART_NAME"
    with pytest.raises(DocsGenError) as e:
        generate_design_report(part_name="x")
    assert e.value.code == "EMPTY_INPUT"
    with pytest.raises(DocsGenError) as e:
        generate_design_report(part_name="x", part_spec=spec, material_id="nope")
    assert e.value.code == "UNKNOWN_MATERIAL"
    with pytest.raises(DocsGenError) as e:
        generate_design_report(part_name="x", part_spec=spec, process="laser")
    assert e.value.code == "INVALID_PROCESS"
    with pytest.raises(DocsGenError) as e:
        generate_design_report(part_name="x", step_path=str(tmp_path / "nope.step"))
    assert e.value.code == "GEOMETRY_NOT_FOUND"
    assert str(tmp_path) not in e.value.message
    with pytest.raises(DocsGenError) as e:
        generate_design_report(part_name="x", part_spec=spec, load_case={"type": "bogus"})
    assert e.value.code in ("INVALID_LOAD_CASE_TYPE", "INVALID_LOAD_CASE")
    with pytest.raises(DocsGenError) as e:
        generate_design_report(part_name="x", part_spec=spec, revisions="v1")
    assert e.value.code == "INVALID_REVISIONS"
    with pytest.raises(DocsGenError) as e:
        generate_design_report(part_name="x", part_spec=spec, revisions=[123])
    assert e.value.code == "INVALID_REVISIONS"
    with pytest.raises(DocsGenError) as e:
        generate_design_report(part_name="x", part_spec=spec, step_path=p_steps["P01"], cost_quantity=0)
    assert e.value.code == "INVALID_INPUT"


# =========================================================================== #
# 5) 加工建议 Markdown + JSON
# =========================================================================== #
def test_dfm_advice_cnc_linked_to_geometry_and_kb(p_steps):
    spec = _load_spec("P01")
    r = generate_dfm_advice(
        process="cnc_milling", material_id="aluminum_6061_t6", part_name="带孔安装板",
        step_path=p_steps["P01"], part_spec=spec, date=DATE,
    )
    assert r["ok"] is True and r["module"] == "docs_gen_dfm_advice"
    assert r["is_estimate"] is True
    assert r["disclaimer"].startswith(DFM_NOTE) and r["reference_note"] == DFM_NOTE
    assert r["process"] == "cnc_milling" and r["process_label"] == "CNC 铣削"
    assert r["material_id"] == "aluminum_6061_t6" and r["process_material_match"] is True
    # real geometry metrics (STEP measured + declared params)
    m = r["metrics"]
    assert m["bbox_x_mm"] == 100.0 and m["bbox_y_mm"] == 60.0 and m["bbox_z_mm"] == 8.0
    assert m["hole_diameter_mm"] == 6.0 and m["hole_depth_mm"] == 8.0
    assert m["internal_corner_radius_mm"] == 5.0 and m["hole_center_to_edge_mm"] == 10.0
    assert r["geometry"]["hole_count"] == 4 and r["geometry"]["max_hole_ld_ratio"] == pytest.approx(8.0 / 6.0, rel=1e-3)
    direct = check_metrics(m, categories=["cnc_milling", "assembly_fit"])
    assert r["kb"]["summary"]["considered"] == direct["summary"]["considered"] == 11
    assert r["kb"]["summary"]["pass"] == direct["summary"]["pass"] == 6
    assert r["kb"]["summary"]["triggered"] == 0 and len(r["kb"]["missing"]) == 5
    advice = r["advice"]
    assert len(advice["setup_and_orientation"]) >= 4
    assert any("毛坯" in s and "110" in s for s in advice["setup_and_orientation"])
    assert any("立铣刀" in s for s in advice["tooling_and_parameters"])
    assert len(advice["risks"]) >= 5  # 5 missing-input rules recorded honestly
    assert all(risk["severity"] == "unchecked" for risk in advice["risks"] if risk["source"] == "knowledge_base")
    assert len(advice["inspection_points"]) >= 4
    assert any("Ø6" in s for s in advice["inspection_points"])

    # JSON payload round-trips and matches the dict
    import json

    payload = json.loads(r["json"])
    assert payload["is_estimate"] is True and payload["module"] == "docs_gen_dfm_advice"
    assert payload["advice"] == advice and payload["metrics"] == m
    assert payload["process"] == "cnc_milling" and payload["material"]["id"] == "aluminum_6061_t6"
    assert r["json_sha256"] == __import__("hashlib").sha256(r["json"].encode("utf-8")).hexdigest()

    md = r["markdown"]
    assert md.startswith("# 加工建议（Machining & DFM Advice）— 带孔安装板")
    assert md.count(DFM_NOTE) >= 5  # top banner + each advice section
    for heading in ("## 1. 输入特征与机检指标", "## 2. 装夹 / 摆放方向建议", "## 3. 刀具 / 喷嘴与工艺参数参考", "## 4. 关键风险与改进建议", "## 5. 检验要点", "## 6. 声明与局限性"):
        assert heading in md
    assert "| `bbox_x_mm` | 100 | geometry:bbox_size_mm |" in md
    assert "| `hole_diameter_mm` | 6 | geometry:holes_min_diameter |" in md
    assert "缺输入未检查（missing_input，不计通过）" in md
    assert "`cnc_pocket_depth_to_width_ratio`" in md
    r_again = generate_dfm_advice(
        process="cnc_milling", material_id="aluminum_6061_t6", part_name="带孔安装板",
        step_path=p_steps["P01"], part_spec=spec, date=DATE,
    )
    assert r["markdown_sha256"] == r_again["markdown_sha256"] and r["json_sha256"] == r_again["json_sha256"]


def test_dfm_advice_fdm_and_sheet_metal_real_kb_hits(p_steps):
    # FDM with STL mesh (overhang analysis real) + explicit small metrics
    f = generate_dfm_advice(
        process="fdm_3d_print", material_id="pla", part_name="支撑块",
        stl_path=p_steps["block_stl"], part_spec=_load_spec("P01"),
        wall_thickness_mm=0.6, layer_height_mm=0.3, perimeter_count=1,
        horizontal_hole_diameter_mm=2.5, overhang_angle_deg=60.0, bridge_span_mm=40.0,
        date=DATE,
    )
    assert f["process_material_match"] is True
    assert f["kb"]["summary"]["considered"] == 13
    hit_ids = set(f["kb"]["summary"]["hit_rule_ids"])
    assert {"fdm_min_wall_thickness", "fdm_layer_height", "fdm_perimeter_count", "fdm_horizontal_hole_shrinkage", "fdm_overhang_angle", "fdm_bridge_span"} <= hit_ids
    sev = f["kb"]["summary"]["hits_by_severity"]
    assert sev["warn"] >= 2 and sev["info"] >= 2
    assert any("0.8" in s or "1.2" in s for s in f["advice"]["improvements"])
    assert any("fdm_min_wall_thickness" in s for s in f["advice"]["improvements"])
    assert f["geometry"]["status"] == "ok" and f["geometry"]["source"] == "stl"
    assert any("STL" in s or "悬垂" in s for s in f["advice"]["setup_and_orientation"])
    assert DFM_NOTE in f["markdown"]
    assert "`.advice`" not in f["markdown"]

    # sheet metal with explicit metrics triggering critical + warn rules
    s = generate_dfm_advice(
        process="sheet_metal", material_id="steel_304", part_name="钣金盖板",
        wall_thickness_mm=2.0, sheet_thickness_mm=2.0, bend_radius_mm=1.0,
        hole_diameter_mm=2.0, hole_to_bend_distance_mm=2.0, flange_height_mm=3.0,
        date=DATE,
    )
    assert s["process_material_match"] is False  # steel_304 typical process is cnc_milling
    assert "不在该材料库典型工艺中" in s["markdown"]
    s_ids = set(s["kb"]["summary"]["hit_rule_ids"])
    assert {"sheet_min_bend_radius", "sheet_hole_to_bend_distance", "sheet_min_flange_height"} <= s_ids
    assert s["kb"]["summary"]["hits_by_severity"]["critical"] >= 1
    assert any(r["severity"] == "critical" and r["rule_id"] == "sheet_min_bend_radius" for r in s["advice"]["risks"])
    assert any("`sheet_min_bend_radius`" in imp for imp in s["advice"]["improvements"])
    import json

    payload = json.loads(s["json"])
    assert payload["process"] == "sheet_metal" and payload["kb"]["categories"] == ["sheet_metal", "assembly_fit"]
    assert DFM_NOTE in s["markdown"]


def test_dfm_advice_errors(p_steps, tmp_path):
    spec = _load_spec("P01")
    with pytest.raises(DocsGenError) as e:
        generate_dfm_advice(process="laser", material_id="pla", part_spec=spec)
    assert e.value.code == "INVALID_PROCESS"
    with pytest.raises(DocsGenError) as e:
        generate_dfm_advice(process="fdm_3d_print", material_id="unobtanium", part_spec=spec)
    assert e.value.code == "UNKNOWN_MATERIAL"
    with pytest.raises(DocsGenError) as e:
        generate_dfm_advice(process="fdm_3d_print", material_id="pla")
    assert e.value.code == "EMPTY_INPUT"
    with pytest.raises(DocsGenError) as e:
        generate_dfm_advice(process="fdm_3d_print", material_id="pla", part_spec=spec, wall_thickness_mm=-1)
    assert e.value.code == "INVALID_METRIC"
    with pytest.raises(DocsGenError) as e:
        generate_dfm_advice(process="fdm_3d_print", material_id="pla", part_spec=spec, no_such_metric=1.0)
    assert e.value.code == "INVALID_METRIC"
    with pytest.raises(DocsGenError) as e:
        generate_dfm_advice(process="fdm_3d_print", material_id="pla", part_spec=spec, extra_metrics={"wall_thickness_mm": float("nan")})
    assert e.value.code == "INVALID_METRIC"
    with pytest.raises(DocsGenError) as e:
        generate_dfm_advice(process="cnc_milling", material_id="aluminum_6061_t6", step_path=str(tmp_path / "nope.step"))
    assert e.value.code == "GEOMETRY_NOT_FOUND"
    with pytest.raises(DocsGenError) as e:
        generate_dfm_advice(process="fdm_3d_print", material_id="pla", stl_path=str(tmp_path / "nope.stl"))
    assert e.value.code == "GEOMETRY_NOT_FOUND"
    with pytest.raises(DocsGenError) as e:
        generate_dfm_advice(process="fdm_3d_print", material_id="pla", part_spec=spec, extra_metrics="nope")
    assert e.value.code == "INVALID_METRIC"


# =========================================================================== #
# 6) 独立 API TestClient 全闭环
# =========================================================================== #
def test_api_capabilities_and_mounted():
    import ais.api_docs_gen as api_mod
    import ais.server as server_mod

    assert api_mod.MOUNTED_IN_SERVER is True
    assert api_mod.ROUTER_PREFIX == "/api/v2/docs"
    server_src = Path(server_mod.__file__).read_text(encoding="utf-8")
    assert "from ais.api_docs_gen import build_docs_gen_router" in server_src
    assert "app.include_router(build_docs_gen_router())" in server_src
    api = api_mod.build_docs_gen_router()
    routes = {(tuple(sorted(r.methods)), r.path) for r in api.routes}
    assert (("GET",), "/api/v2/docs/capabilities") in routes
    for name in ("section-view", "detail-view", "assembly-guide", "design-report", "dfm-advice"):
        assert (("POST",), f"/api/v2/docs/{name}") in routes
    assert len(api.routes) == 6
    app = FastAPI()
    app.include_router(api)
    tc = TestClient(app)
    r = tc.get("/api/v2/docs/capabilities")
    assert r.status_code == 200
    cap = r.json()
    assert cap["module"] == "engineering_docs_api" and cap["mounted_in_server"] is True
    assert cap["offline"] is True and cap["outbound_network"] is False
    assert cap["new_dependencies"] is False and cap["requires_api_key"] is False
    assert [d["id"] for d in cap["deliverables"]] == ["section_view", "detail_view", "assembly_guide", "design_report", "dfm_advice"]
    assert cap["deliverables"][0]["media_type"] == "image/svg+xml"
    assert cap["constants"]["section_axes"] == ["x", "y", "z"]
    assert cap["constants"]["hatch_angle_deg"] == 45.0
    assert cap["constants"]["processes"] == ["fdm_3d_print", "cnc_milling", "sheet_metal"]
    assert DFM_NOTE in cap["disclaimers"]["dfm"]
    assert "3D 有限元" in cap["disclaimers"]["stress"]


def test_api_all_five_endpoints_closed_loop(api_env):
    tc, p01, p02 = api_env["tc"], api_env["p01"], api_env["p02"]

    # 1) section-view JSON + SVG download (query and body flag)
    body = {"step_path": str(p01), "axis": "z", "offset_mm": 4, "date": DATE}
    r = tc.post("/api/v2/docs/section-view", json=body)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["ok"] is True and j["section"]["loop_count"] == 5
    _parse_svg(j["svg"])
    dl = tc.post("/api/v2/docs/section-view?download=1", json=body)
    assert dl.status_code == 200 and dl.headers["content-type"].startswith("image/svg+xml")
    assert dl.headers["content-disposition"] == 'attachment; filename="p01-section-z.svg"'
    assert dl.headers["x-ais-docs-sha256"] == j["svg_sha256"]
    assert dl.content.decode("utf-8") == j["svg"]
    dl_body = tc.post("/api/v2/docs/section-view", json={**body, "download": True})
    assert dl_body.status_code == 200 and dl_body.headers["content-type"].startswith("image/svg+xml")
    # determinism over HTTP
    assert tc.post("/api/v2/docs/section-view", json=body).json()["svg_sha256"] == j["svg_sha256"]

    # 2) detail-view JSON + SVG download
    dbody = {"step_path": str(p01), "radius_mm": 8, "center": [40, 0], "magnification": 2, "label": "I", "date": DATE}
    rd = tc.post("/api/v2/docs/detail-view", json=dbody)
    assert rd.status_code == 200, rd.text
    dj = rd.json()
    assert dj["detail"]["label_text"] == "I (2:1)"
    _parse_svg(dj["svg"])
    ddl = tc.post("/api/v2/docs/detail-view?download=1", json=dbody)
    assert ddl.status_code == 200 and ddl.headers["content-type"].startswith("image/svg+xml")
    assert ddl.headers["content-disposition"] == 'attachment; filename="p01-detail-I.svg"'

    # 3) assembly-guide JSON + markdown download
    abody = {
        "assembly_name": "D4 API 装配",
        "parts": [
            {"part_id": "plate", "name": "带孔安装板", "part_number": "P01", "step_path": str(p01), "material_id": "aluminum_6061_t6"},
            {"part_id": "bracket", "name": "L 形支架", "part_number": "P02", "step_path": str(p02), "material_id": "aluminum_6061_t6",
             "transform": {"translation": [0, 0, 30], "rotation_deg": [0, 0, 0]}},
        ],
        "date": DATE,
    }
    ra = tc.post("/api/v2/docs/assembly-guide", json=abody)
    assert ra.status_code == 200, ra.text
    aj = ra.json()
    assert aj["summary"]["interference_result"] == "pass" and aj["bom"]["status"] == "complete"
    assert "# 装配说明书（Assembly Guide）— D4 API 装配" in aj["markdown"]
    adl = tc.post("/api/v2/docs/assembly-guide?download=1", json=abody)
    assert adl.status_code == 200 and adl.headers["content-type"].startswith("text/markdown")
    assert adl.headers["content-disposition"].startswith('attachment; filename="D4_API')
    assert adl.content.decode("utf-8") == aj["markdown"]

    # 4) design-report JSON + markdown download (spec_fixture P01 + step_path + cost + analytical stress)
    drbody = {
        "part_name": "带孔安装板",
        "spec_fixture": "P01",
        "step_path": str(p01),
        "material_id": "aluminum_6061_t6",
        "process": "cnc_milling",
        "include_cost": True,
        "load_case": {"type": "cantilever_end_load", "load_n": 100, "length_mm": 50, "section": {"type": "rectangle", "b_mm": 10, "h_mm": 6}},
        "date": DATE,
    }
    rdr = tc.post("/api/v2/docs/design-report", json=drbody)
    assert rdr.status_code == 200, rdr.text
    drj = rdr.json()
    assert drj["report"]["geometry"]["bbox_size_mm"] == pytest.approx([100, 60, 8])
    assert drj["report"]["cost"]["available"] is True and drj["report"]["stress"]["available"] is True
    assert "设计说明书（Design Report）" in drj["markdown"]
    drdl = tc.post("/api/v2/docs/design-report?download=1", json=drbody)
    assert drdl.status_code == 200 and drdl.headers["content-type"].startswith("text/markdown")
    assert drdl.content.decode("utf-8") == drj["markdown"]

    # 5) dfm-advice JSON + markdown/json downloads
    fbody = {
        "process": "cnc_milling", "material_id": "aluminum_6061_t6",
        "part_name": "带孔安装板", "step_path": str(p01), "spec_fixture": "P01", "date": DATE,
    }
    rf = tc.post("/api/v2/docs/dfm-advice", json=fbody)
    assert rf.status_code == 200, rf.text
    fj = rf.json()
    assert fj["advice"]["setup_and_orientation"] and DFM_NOTE in fj["markdown"]
    assert fj["kb"]["summary"]["considered"] == 11
    fmd = tc.post("/api/v2/docs/dfm-advice?download=markdown", json=fbody)
    assert fmd.status_code == 200 and fmd.headers["content-type"].startswith("text/markdown")
    assert fmd.content.decode("utf-8") == fj["markdown"]
    fjs = tc.post("/api/v2/docs/dfm-advice?download=json", json=fbody)
    assert fjs.status_code == 200 and fjs.headers["content-type"].startswith("application/json")
    assert fjs.content.decode("utf-8") == fj["json"]

    # 6) controlled fixture P01 sandbox build through the API
    rf2 = tc.post("/api/v2/docs/section-view", json={"fixture": "P01", "axis": "z", "offset_mm": 4, "date": DATE})
    assert rf2.status_code == 200, rf2.text
    assert rf2.json()["section"]["label_text"] == j["section"]["label_text"]


def test_api_path_security_and_error_envelopes(api_env, tmp_path):
    tc = api_env["tc"]
    base, allowed = api_env["base"], api_env["allowed"]
    p01 = api_env["p01"]

    def err(resp, status, code, leak: tuple[str, ...] = ()):
        assert resp.status_code == status, (resp.status_code, resp.text[:300])
        body = resp.json()
        assert body["ok"] is False and body["error"]["code"] == code, body
        assert "module" in body
        for lk in leak:
            assert lk not in resp.text, f"response leaked path fragment {lk!r}"
        return body

    # path traversal / control chars / relative / outside roots / symlink escape
    err(tc.post("/api/v2/docs/section-view", json={"step_path": str(allowed / ".." / "outside" / "secret.step")}), 400, "PATH_TRAVERSAL_DETECTED", leak=(str(base),))
    err(tc.post("/api/v2/docs/section-view", json={"step_path": str(p01) + "\n"}), 400, "PATH_TRAVERSAL_DETECTED")
    err(tc.post("/api/v2/docs/section-view", json={"step_path": str(p01).replace("p01", "p\x0001")}), 400, "PATH_TRAVERSAL_DETECTED")
    err(tc.post("/api/v2/docs/section-view", json={"step_path": "relative/part.step"}), 400, "INVALID_PATH")
    err(tc.post("/api/v2/docs/section-view", json={"step_path": "/etc/passwd"}), 403, "PATH_NOT_ALLOWED")
    secret = base / "outside" / "secret.step"
    secret.parent.mkdir(exist_ok=True)
    shutil.copy(p01, secret)
    err(tc.post("/api/v2/docs/section-view", json={"step_path": str(secret)}), 403, "PATH_NOT_ALLOWED", leak=(str(base),))
    link = allowed / "link.step"
    if not link.exists():
        link.symlink_to(secret)
    err(tc.post("/api/v2/docs/section-view", json={"step_path": str(link)}), 403, "PATH_NOT_ALLOWED", leak=(str(base),))
    err(tc.post("/api/v2/docs/section-view", json={"step_path": str(allowed / "missing.step")}), 404, "FILE_NOT_FOUND", leak=(str(allowed),))
    empty = allowed / "empty.step"
    empty.write_bytes(b"")
    err(tc.post("/api/v2/docs/section-view", json={"step_path": str(empty)}), 422, "EMPTY_FILE", leak=(str(allowed),))
    notstep = allowed / "model.obj"
    notstep.write_text("v 0 0 0\n", encoding="utf-8")
    err(tc.post("/api/v2/docs/section-view", json={"step_path": str(notstep)}), 422, "UNSUPPORTED_FORMAT")
    corrupt = allowed / "corrupt.step"
    corrupt.write_text("this is not a STEP file\n", encoding="utf-8")
    err(tc.post("/api/v2/docs/section-view", json={"step_path": str(corrupt)}), 422, "GEOMETRY_LOAD_FAILED", leak=(str(allowed),))
    # request shape errors
    err(tc.post("/api/v2/docs/section-view", json={}), 422, "MISSING_GEOMETRY_INPUT")
    err(tc.post("/api/v2/docs/section-view", json={"step_path": str(p01), "fixture": "P01"}), 422, "INVALID_REQUEST")
    err(tc.post("/api/v2/docs/section-view", json={"fixture": "P99"}), 404, "FIXTURE_NOT_FOUND")
    err(tc.post("/api/v2/docs/section-view", json={"step_path": str(p01), "axis": "z", "offset_mm": 88}), 422, "SECTION_OFFSET_OUT_OF_RANGE")
    err(tc.post("/api/v2/docs/section-view", json={"step_path": str(p01), "axis": "q"}), 422, "INVALID_AXIS")
    err(tc.post("/api/v2/docs/section-view", json={"step_path": str(p01), "scale": 50}), 422, "SCALE_CONTENT_OVERFLOW")
    # detail-view errors
    err(tc.post("/api/v2/docs/detail-view", json={"step_path": str(p01), "radius_mm": -1}), 422, "INVALID_RADIUS")
    err(tc.post("/api/v2/docs/detail-view", json={"step_path": str(p01), "radius_mm": 8, "center": [999, 999]}), 422, "DETAIL_EMPTY")
    err(tc.post("/api/v2/docs/detail-view", json={"step_path": str(p01), "radius_mm": 8, "view": "nope"}), 422, "INVALID_VIEW")
    # assembly-guide errors
    err(tc.post("/api/v2/docs/assembly-guide", json={"parts": []}), 422, "EMPTY_PARTS")
    err(tc.post("/api/v2/docs/assembly-guide", json={}), 422, "EMPTY_PARTS")
    err(tc.post("/api/v2/docs/assembly-guide", json={"parts": [{"part_id": "a", "step_path": str(allowed / ".." / "x.step")}]}), 400, "PATH_TRAVERSAL_DETECTED")
    err(tc.post("/api/v2/docs/assembly-guide", json={"parts": [{"part_id": "a", "step_path": str(secret)}]}), 403, "PATH_NOT_ALLOWED")
    err(tc.post("/api/v2/docs/assembly-guide", json={"parts": [{"part_id": "a"}], "tolerance_stack": {"dimensions": []}}), 422, "INVALID_TOLERANCE_STACK")
    # design-report errors
    err(tc.post("/api/v2/docs/design-report", json={"part_name": "x"}), 422, "EMPTY_INPUT")
    err(tc.post("/api/v2/docs/design-report", json={"part_name": "x", "spec_fixture": "P01", "material_id": "nope"}), 422, "UNKNOWN_MATERIAL")
    err(tc.post("/api/v2/docs/design-report", json={"part_name": "x", "spec_fixture": "P99"}), 404, "FIXTURE_NOT_FOUND")
    err(tc.post("/api/v2/docs/design-report", json={"part_name": "x", "step_path": str(p01), "stl_path": str(p01)}), 422, "INVALID_REQUEST")
    err(tc.post("/api/v2/docs/design-report", json={"part_name": "x", "spec_fixture": "P01", "part_spec": {"a": 1}}), 422, "INVALID_REQUEST")
    # dfm-advice errors
    err(tc.post("/api/v2/docs/dfm-advice", json={"material_id": "pla", "spec_fixture": "P01"}), 422, "INVALID_PROCESS")
    err(tc.post("/api/v2/docs/dfm-advice", json={"process": "fdm_3d_print", "spec_fixture": "P01"}), 422, "UNKNOWN_MATERIAL")
    err(tc.post("/api/v2/docs/dfm-advice", json={"process": "fdm_3d_print", "material_id": "pla", "spec_fixture": "P01", "download": "pdf"}), 422, "INVALID_REQUEST")
    # missing allowed roots → 403 (safe default)
    app2 = FastAPI()
    from ais.api_docs_gen import build_docs_gen_router

    app2.include_router(build_docs_gen_router())
    tc2 = TestClient(app2)
    r = tc2.post("/api/v2/docs/section-view", json={"step_path": str(p01)})
    assert r.status_code == 403 and r.json()["error"]["code"] == "PATH_NOT_ALLOWED"
    # error responses are never binary
    resp = tc.post("/api/v2/docs/section-view", json={"step_path": str(secret)})
    assert not resp.headers.get("content-type", "").startswith(("image/", "model/", "text/markdown"))


# =========================================================================== #
# 7) 守卫：受保护文件 0 字节 / 零新依赖 / 零外呼 / 无本机路径 / PROGRESS
# =========================================================================== #
def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)


def test_protected_files_and_server_py_zero_byte_diff():
    # CI 浅克隆（actions/checkout 默认 fetch-depth=1）拿不到基线对象时，按仓内全部同类守卫
    # （D1/D2/D3 / C1–C7 等）同口径诚实 skip；本地完整克隆照常严格断言。
    try:
        which = subprocess.run(["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=str(REPO_ROOT), capture_output=True, timeout=20)
    except Exception:  # pragma: no cover
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")
    targets = [*PROTECTED_11]
    res = _git("diff", "--numstat", BASE_COMMIT, "--", *targets)
    assert res.returncode == 0, res.stderr
    lines = [ln for ln in res.stdout.strip().splitlines() if ln.strip()]
    assert lines == [], f"protected files changed: {lines}"
    st = _git("status", "--porcelain", "--", *targets)
    assert st.returncode == 0
    assert st.stdout.strip() == "", st.stdout
    # 统一挂载 D 系列棒：ais/server.py 单列为「只增不删、最多 +12 行」（D2/D3/D4/D7 各 3 行）
    sres = _git("diff", "--numstat", BASE_COMMIT, "--", "ais/server.py")
    assert sres.returncode == 0, sres.stderr
    if sres.stdout.strip():
        added_s, deleted_s, _rest = sres.stdout.strip().split("\t", 2)
        assert int(deleted_s) == 0, f"ais/server.py deleted lines: {sres.stdout}"
        assert int(added_s) <= 12, f"ais/server.py added more than the allowed 12 mount lines (D2~D7): {sres.stdout}"


def test_zero_new_dependencies_and_zero_outbound(monkeypatch, p_steps):
    import sys

    stdlib = set(sys.stdlib_module_names)
    allowed_external = {"fastapi", "pydantic", "build123d", "ais"}
    for f in NEW_FILES[:-1]:  # source files (exclude test file itself)
        tree = ast.parse(f.read_text(encoding="utf-8"))
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                mods.add(node.module.split(".")[0])
        extra = {m for m in mods if m not in stdlib and m not in allowed_external}
        assert not extra, f"{f.name} imports unexpected modules: {sorted(extra)}"
    # textual scan: no network/secret markers (allow SVG namespace URI only)
    for f in NEW_FILES[:-1]:
        text = f.read_text(encoding="utf-8")
        assert "http://" not in text.replace("http://www.w3.org/2000/svg", "")
        assert "https://" not in text
        for bad in ("requests.", "urllib", "httpx", "http.client", "subprocess", "socket", "aiohttp"):
            assert bad not in text, f"{f.name} references forbidden outbound module {bad!r}"
    # zero outbound calls during all 5 generators (block socket.connect)
    calls: list[Any] = []

    def _blocked(*a, **k):  # pragma: no cover - should never run
        calls.append(a)
        raise AssertionError("outbound network call attempted")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    generate_section_view_svg(p_steps["P01"], axis="z", offset_mm=4, date=DATE)
    generate_detail_view_svg(p_steps["P01"], radius_mm=8, center=[40, 0], date=DATE)
    generate_design_report(part_name="带孔安装板", part_spec=_load_spec("P01"), step_path=p_steps["P01"], material_id="aluminum_6061_t6", process="cnc_milling", include_cost=True, date=DATE)
    generate_dfm_advice(process="cnc_milling", material_id="aluminum_6061_t6", part_spec=_load_spec("P01"), step_path=p_steps["P01"], date=DATE)
    generate_assembly_guide(_assembly_parts(p_steps), date=DATE)
    assert calls == []


def test_new_files_no_local_paths_or_secrets_and_progress_line():
    forbidden = ["/work" + "space", "." + "scratch", "/Us" + "ers/", "C:" + "\\", "sk-" + "live", "ghp" + "_", "github_" + "pat_", "PRIVATE " + "KEY"]
    for f in NEW_FILES:
        text = f.read_text(encoding="utf-8")
        for bad in forbidden:
            assert bad not in text, f"{f.name} contains forbidden marker {bad!r}"
    # PROGRESS.md: D4 → D3 → D2 → D1 → 统一挂载… relative order; newer entries (D5, ...) may sit above D4
    # but D4 must stay above D3 → D2 and D1 line must stay above 统一挂载 / C7 (神里绫华 #635 同口径).
    lines = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    idx_status = next(i for i, ln in enumerate(lines) if ln.startswith("## 当前状态"))
    bullets = [(i, ln) for i, ln in enumerate(lines[idx_status + 1 :], start=idx_status + 1) if ln.startswith("- **")]
    assert len(bullets) >= 3
    d4_index = next((k for k, (_, ln) in enumerate(bullets) if "D4：工程文档补齐" in ln), -1)
    d3_index = next((k for k, (_, ln) in enumerate(bullets) if "D3：导出补齐" in ln), -1)
    d2_index = next((k for k, (_, ln) in enumerate(bullets) if "D2：提示词工程" in ln), -1)
    assert d4_index >= 0, "PROGRESS.md 当前状态区块缺少 D4 行"
    d4_line = bullets[d4_index][1]
    assert d4_index < d3_index == d4_index + 1 and d2_index == d3_index + 1, (
        f"D4 line must sit atop D3 → D2 (newer entries may sit above): d4={d4_index}, d3={d3_index}, d2={d2_index}")
    d1_index = next((k for k, (_, ln) in enumerate(bullets) if "D1：3D 查看器补齐" in ln), -1)
    mount_index = next((k for k, (_, ln) in enumerate(bullets) if "统一挂载 C6+C7" in ln), -1)
    c7_index = next((k for k, (_, ln) in enumerate(bullets) if "feat/c7-connector-and-cloud-pipeline" in ln), -1)
    assert d1_index >= 0 and mount_index >= 0 and c7_index >= 0, "PROGRESS.md missing D1 / 统一挂载 / C7 lines"
    assert d4_index < d1_index < mount_index and d1_index < c7_index
    for token in ("D4", "工程文档补齐", "模块 K", "feat/d4-engineering-docs", "ais/docs_gen", "ais/api_docs_gen.py", "ais/server.py", "0 字节", "MOUNTED_IN_SERVER = False", "test_d4_engineering_docs.py"):
        assert token in d4_line, f"PROGRESS D4 line missing token {token!r}"
    for bad in forbidden:
        assert bad not in d4_line
