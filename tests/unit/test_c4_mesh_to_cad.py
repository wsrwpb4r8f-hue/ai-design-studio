"""C4 图片转 3D 网格 + 网格转 CAD 调研与可行性实测：零新依赖原型单测。

覆盖：
  * 能力契约 ``reverse_capabilities_document``：只读、零外呼、不装模型、``image_to_mesh`` 恒
    unavailable/not_executed、阈值公开；确认 ``ais/server.py`` 未挂载 ``/api/v2/reverse``。
  * 网格体检：闭合性 / boundary 边 / 非流形边 / 绕序 / 连通分量 / 欧拉数 / 面积 / 体积 /
    包围盒 / 主惯性轴对齐（含退化特征值处理）。
  * 真拟合（合成规则件）：40×30×10 长方体 STL、Ø40×20 圆柱 STL、旋转+平移后的盒子与圆柱、
    OBJ 与 3MF 字节输入；门禁、置信度、残差、体积/包围盒误差；导出真实 build123d B-rep STEP
    并独立回读（体积误差、包围盒误差、实体/面计数、CYLINDER/PLANE 面类型）。
  * 诚实拒收：P01 带孔安装板 / P02 L 形支架 / P03 多孔法兰的真实 STL，球面自由曲面、
    故意加径向噪声的扭曲圆柱、开放（丢面）网格、非流形网格、反向绕序网格、多连通分量网格；
    均返回 ``status=unsupported`` 且原因/逐候选诊断可审计，``export_fitted_step`` 拒绝导出。
  * API：独立 FastAPI 挂载 ``build_reverse_router`` 的 GET/POST 正负例与错误信封；
    纯 Python 入口 ``reverse_analyze_bytes``。
  * 卫生与边界：零新依赖（AST 检查 import）、零网络（socket 被拦截也不报错）、11 个受保护
    文件与 ``ais/server.py`` 相对基线 c768c66 均 0 字节改动、无本机绝对路径/密钥痕迹。
"""

from __future__ import annotations

import ast
import base64
import copy
import json
import math
import re
import socket
import subprocess
from pathlib import Path

import build123d as bd
import numpy as np
import pytest
import trimesh
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ais.api_reverse import (
    MOUNTED_IN_SERVER,
    ROUTER_PREFIX,
    build_reverse_router,
    reverse_analyze_bytes,
    reverse_capabilities_document,
)
from ais.config import load_settings
from ais.reverse.mesh_to_cad import (
    BOX_MAX_VOLUME_REL_ERR,
    BOX_MIN_NORMAL_AREA_FRACTION,
    CYL_MAX_VOLUME_REL_ERR,
    CYL_MIN_NORMAL_AREA_FRACTION,
    MAX_MESH_BYTES,
    MIN_CONFIDENCE,
    MODULE_NAME,
    SUPPORTED_MESH_SUFFIXES,
    MeshReverseError,
    analyze_mesh_bytes,
    analyze_mesh_file,
    export_fitted_step,
    inspect_mesh,
    load_mesh_file,
)
from ais.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMMIT = "c768c6662721a8bdf824c612edd4f3f2e3f16cdf"
PROTECTED_FILES = [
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

ANALYTIC_BBOX_MM = {"P01": [100.0, 60.0, 8.0], "P02": [80.0, 50.0, 60.0], "P03": [120.0, 120.0, 12.0]}


# =========================================================================== #
# 固件（session 级，尽量便宜）
# =========================================================================== #
@pytest.fixture(scope="module")
def stl_set(tmp_path_factory):
    """合成规则件 + 破损/扭曲负例的 STL 字节。"""
    d = tmp_path_factory.mktemp("c4-stl")
    out: dict[str, dict] = {}

    box = bd.Box(40, 30, 10)
    p = d / "box_40x30x10.stl"
    bd.export_stl(box, str(p))
    out["box"] = {"path": p, "bytes": p.read_bytes(), "filename": "box_40x30x10.stl"}

    rot_box = (
        bd.Box(40, 30, 10)
        .rotate(bd.Axis.X, 25)
        .rotate(bd.Axis.Y, 15)
        .rotate(bd.Axis.Z, 40)
        .translate(bd.Vector(100, -50, 25))
    )
    p = d / "box_rotated_translated.stl"
    bd.export_stl(rot_box, str(p))
    out["box_rot"] = {"path": p, "bytes": p.read_bytes(), "filename": "box_rotated_translated.stl"}

    cyl = bd.Cylinder(20, 20)
    p = d / "cyl_r20_h20.stl"
    bd.export_stl(cyl, str(p))
    out["cyl"] = {"path": p, "bytes": p.read_bytes(), "filename": "cyl_r20_h20.stl"}

    rot_cyl = cyl.rotate(bd.Axis.X, 35).rotate(bd.Axis.Y, 20).translate(bd.Vector(-10, 20, 15))
    p = d / "cyl_rotated_translated.stl"
    bd.export_stl(rot_cyl, str(p))
    out["cyl_rot"] = {"path": p, "bytes": p.read_bytes(), "filename": "cyl_rotated_translated.stl"}

    # 球面（自由曲面）→ 无平面聚类候选
    sph = trimesh.creation.icosphere(subdivisions=2, radius=20)
    out["sphere"] = {"bytes": sph.export(file_type="stl"), "filename": "sphere.stl"}

    # 故意扭曲：圆柱侧面叠加径向正弦噪声 0.8 mm（网格仍闭合，但残差远超门禁）
    m = trimesh.creation.cylinder(radius=20, height=20, sections=64)
    ang = np.arctan2(m.vertices[:, 1], m.vertices[:, 0])
    noise = 0.8 * np.sin(5.0 * ang)
    m.vertices[:, 0] += np.cos(ang) * noise
    m.vertices[:, 1] += np.sin(ang) * noise
    out["noisy_cyl"] = {
        "bytes": trimesh.Trimesh(m.vertices, m.faces, process=False).export(file_type="stl"),
        "filename": "noisy_cyl.stl",
    }

    # 开放破损：删掉长方体的 2 个三角面（留下边界边）
    mb = trimesh.load(str(out["box"]["path"]), force="mesh")
    out["open"] = {
        "bytes": trimesh.Trimesh(mb.vertices, mb.faces[2:], process=False).export(file_type="stl"),
        "filename": "open_box.stl",
    }

    # 非流形：沿一条已有边加一片“鳍”
    nf_v = np.vstack([mb.vertices, [[0.0, 0.0, 25.0]]])
    nf_f = np.vstack([mb.faces, [[0, 1, 8]]])
    out["nonmanifold"] = {
        "bytes": trimesh.Trimesh(nf_v, nf_f, process=False).export(file_type="stl"),
        "filename": "nonmanifold_box.stl",
    }

    # 反向绕序（带符号体积为负）
    out["inverted"] = {
        "bytes": trimesh.Trimesh(mb.vertices, mb.faces[:, ::-1], process=False).export(file_type="stl"),
        "filename": "inverted_box.stl",
    }

    # 两个不相连的盒子（多连通分量）
    b1 = trimesh.creation.box(extents=(10, 10, 10))
    b2 = trimesh.creation.box(extents=(10, 10, 10))
    b2.apply_translation([30, 0, 0])
    two = trimesh.util.concatenate([b1, b2])
    out["two_components"] = {
        "bytes": trimesh.Trimesh(two.vertices, two.faces, process=False).export(file_type="stl"),
        "filename": "two_boxes.stl",
    }

    # 同一盒子经仓内 C2 导出器转成 OBJ 与 3MF（真实字节输入）
    step = d / "box.step"
    assert bd.export_step(box, str(step))
    from ais.export.obj import export_obj_from_step
    from ais.export.threemf import export_3mf_from_step

    out["obj_bytes"] = export_obj_from_step(step).obj
    out["3mf_bytes"] = export_3mf_from_step(step).threemf
    out["step_path"] = step
    out["dir"] = d
    return out


def _err_codes(fit: dict) -> list[str]:
    out: list[str] = []
    for c in fit.get("candidate_diagnostics", []):
        out.extend(c.get("rejection_reasons", []))
    return out


# =========================================================================== #
# 1) 能力契约 & 未挂载
# =========================================================================== #
def test_capabilities_contract_and_not_mounted_in_server(tmp_path):
    doc = reverse_capabilities_document()
    assert doc["module"] == MODULE_NAME
    assert doc["router_prefix"] == ROUTER_PREFIX == "/api/v2/reverse"
    assert doc["mounted_in_server"] is False and MOUNTED_IN_SERVER is False
    assert doc["mount_status"] == "not_mounted_by_c4_awaiting_review"
    assert doc["read_only"] is True
    assert doc["outbound_network"] is False
    assert doc["paid_api_used"] is False
    assert doc["installs_packages"] is False
    assert doc["supported_input_formats"] == ["stl", "obj", "3mf"]
    assert doc["max_mesh_bytes"] == MAX_MESH_BYTES

    ops = doc["operations"]
    assert ops["mesh_health_check"]["status"] == "available"
    assert ops["primitive_fit"]["status"] == "prototype_available"
    assert ops["primitive_fit"]["fit_types"] == ["box", "cylinder"]
    assert ops["primitive_fit"]["thresholds"]["box"]["min_normal_area_fraction"] == BOX_MIN_NORMAL_AREA_FRACTION
    assert ops["primitive_fit"]["thresholds"]["cylinder"]["max_volume_relative_error"] == CYL_MAX_VOLUME_REL_ERR
    # image→3D 诚实不可用
    i2m = ops["image_to_mesh"]
    assert i2m["status"] == "unavailable" and i2m["executed"] is False
    assert i2m["reasons"] == ["no_local_image_to_3d_model_installed"]
    assert i2m["models_installed"] == []
    assert set(i2m["models_evaluated_in_report"]) == {"TripoSR", "InstantMesh", "TRELLIS", "Hunyuan3D-2", "SF3D"}
    # 自由曲面逆向诚实不支持
    assert ops["freeform_mesh_to_brep"]["status"] == "unsupported"
    # STEP 后端在本机可用（build123d 0.15）
    assert ops["mesh_to_brep_step"]["status"] == "available_for_fitted_primitives_only"
    assert ops["mesh_to_brep_step"]["backend"]["available"] is True
    assert ops["mesh_to_brep_step"]["backend"]["backend"] == "build123d"

    # 确认 ais/server.py 未挂载 /api/v2/reverse
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    app = create_app(settings=settings, enable_live_vlm=False)
    paths = {getattr(r, "path", "") for r in app.routes}
    assert not any(p.startswith("/api/v2/reverse") for p in paths), "C4 must not mount /api/v2/reverse in server.py"

    text = json.dumps(doc, ensure_ascii=False)
    assert str(tmp_path) not in text
    assert "/api/v2/reverse/analyze" in text


# =========================================================================== #
# 2) 网格体检
# =========================================================================== #
def test_health_check_real_box_stl(stl_set):
    r = analyze_mesh_bytes(stl_set["box"]["bytes"], stl_set["box"]["filename"])
    h = r["health"]
    assert h["vertex_count"] == 8 and h["face_count"] == 12
    assert h["boundary_edge_count"] == 0
    assert h["non_manifold_edge_count"] == 0
    assert h["inconsistent_winding_edge_count"] == 0
    assert h["watertight"] is True and h["winding_consistent"] is True
    assert h["connected_components"] == 1
    assert h["euler_characteristic"] == 2 and h["genus"] == 0
    assert h["surface_area_mm2"] == pytest.approx(3800.0, abs=1e-6)
    assert h["volume_mm3"] == pytest.approx(12000.0, abs=1e-6)
    assert h["bbox"]["size_mm"] == pytest.approx([40.0, 30.0, 10.0], abs=1e-6)
    assert h["volume_centroid_mm"] == pytest.approx([0.0, 0.0, 0.0], abs=1e-6)
    assert h["axis_aligned"] is True
    assert h["covariance_offdiag_ratio"] <= 1e-9
    assert h["principal_axis_max_off_angle_deg"] <= 1e-6
    assert sorted(h["principal_extents_mm"], reverse=True) == pytest.approx([40.0, 30.0, 10.0], abs=1e-6)
    assert r["source"]["format"] == "stl"
    assert r["source"]["basename"] == "box_40x30x10.stl"
    assert r["source"]["bytes"] == len(stl_set["box"]["bytes"])
    assert len(r["source"]["sha256"]) == 64
    assert str(stl_set["dir"]) not in json.dumps(r, ensure_ascii=False)


def test_health_rotated_box_reports_not_axis_aligned(stl_set):
    h = analyze_mesh_bytes(stl_set["box_rot"]["bytes"], stl_set["box_rot"]["filename"])["health"]
    assert h["watertight"] is True and h["genus"] == 0
    assert h["axis_aligned"] is False
    assert h["covariance_offdiag_ratio"] > 0.1
    assert h["principal_axis_max_off_angle_deg"] > 10.0
    assert h["volume_mm3"] == pytest.approx(12000.0, rel=1e-5)


def test_health_degenerate_principal_axis_handled_for_cylinder(stl_set):
    r = analyze_mesh_bytes(stl_set["cyl"]["bytes"], stl_set["cyl"]["filename"])
    h = r["health"]
    # 圆柱两个横向特征值相等：特征向量不唯一，但主轴仍与世界 Z 对齐
    assert h["principal_axis_degenerate"][0] is True or h["principal_axis_degenerate"][1] is True
    assert h["axis_aligned"] is True
    assert h["principal_axis_off_angles_deg"][2] is not None
    assert h["principal_axis_off_angles_deg"][2] <= 1e-3
    assert h["watertight"] is True and h["genus"] == 0
    assert h["volume_mm3"] == pytest.approx(math.pi * 400 * 20, rel=0.002)


# =========================================================================== #
# 3) 真拟合：长方体 / 圆柱 + 旋转平移 + STEP 回读
# =========================================================================== #
def test_box_fit_accepted_with_gates_and_diagnostics(stl_set):
    fit = analyze_mesh_bytes(stl_set["box"]["bytes"], stl_set["box"]["filename"])["fit"]
    assert fit["status"] == "fitted" and fit["fit_type"] == "box"
    assert fit["reason"] is None
    assert fit["confidence"] >= 0.99
    box = fit["parameters"]["box"]
    assert sorted(box["size_mm"]) == pytest.approx([10.0, 30.0, 40.0], abs=1e-6)
    assert box["volume_mm3"] == pytest.approx(12000.0, abs=1e-6)
    assert box["aabb_size_mm"] == pytest.approx([40.0, 30.0, 10.0], abs=1e-6)
    assert box["bbox_mesh_aabb_size_mm"] == pytest.approx([40.0, 30.0, 10.0], abs=1e-6)
    err = fit["errors"]
    assert err["max_residual_mm"] <= 1e-6
    assert err["rms_residual_mm"] <= 1e-6
    assert err["volume_relative_error"] <= 1e-6
    assert err["bbox_max_error_mm"] <= 1e-6
    # box 候选被接受；同轴候选 cylinder 明确拒收（体积/角间隙）
    diag = fit["candidate_diagnostics"]
    box_c = [c for c in diag if c["fit_type"] == "box"]
    cyl_c = [c for c in diag if c["fit_type"] == "cylinder"]
    assert len(box_c) == 1 and box_c[0]["accepted"] is True and box_c[0]["rejection_reasons"] == []
    assert box_c[0]["metrics"]["normal_area_fraction"] == 1.0
    assert cyl_c and all(c["accepted"] is False for c in cyl_c)
    assert all("volume_relative_error_above_gate" in c["rejection_reasons"] for c in cyl_c)
    assert "honesty_note" in fit and "unsupported" in fit["honesty_note"]


def test_box_step_export_and_readback_exact(stl_set, tmp_path):
    fit = analyze_mesh_bytes(stl_set["box"]["bytes"], stl_set["box"]["filename"])["fit"]
    out = tmp_path / "box_fitted.step"
    res = export_fitted_step(fit, out_path=out)
    assert out.is_file() and out.read_bytes() == res["step_bytes"]
    assert res["step_bytes"].lstrip().startswith(b"ISO-10303-21")
    m = res["metrics"]
    assert m["fit_type"] == "box" and m["step_header_ok"] is True
    assert m["is_valid"] is True and m["solid_count"] == 1 and m["face_count"] == 6
    assert m["face_geom_types"] == ["PLANE"]
    assert m["volume_step_mm3"] == pytest.approx(12000.0, abs=1e-6)
    assert m["step_vs_analytic_volume_rel_error"] <= 1e-9
    assert m["step_vs_mesh_volume_rel_error"] <= 1e-9
    assert m["bbox_step_vs_analytic_max_error_mm"] <= 1e-6
    assert m["bbox_step_vs_mesh_max_error_mm"] <= 1e-6
    assert m["bbox_step_size_mm"] == pytest.approx([40.0, 30.0, 10.0], abs=1e-6)
    assert str(tmp_path) not in json.dumps(m, ensure_ascii=False)


def test_rotated_translated_box_fit_and_step_readback(stl_set, tmp_path):
    fit = analyze_mesh_bytes(stl_set["box_rot"]["bytes"], stl_set["box_rot"]["filename"])["fit"]
    assert fit["status"] == "fitted" and fit["fit_type"] == "box"
    box = fit["parameters"]["box"]
    assert sorted(box["size_mm"]) == pytest.approx([10.0, 30.0, 40.0], abs=2e-3)
    assert box["center_mm"] == pytest.approx([100.0, -50.0, 25.0], abs=2e-2)
    assert fit["confidence"] >= 0.99
    assert fit["errors"]["max_residual_mm"] <= 1e-4
    assert fit["errors"]["volume_relative_error"] <= 1e-5
    res = export_fitted_step(fit, out_path=tmp_path / "rot.step")
    m = res["metrics"]
    assert m["is_valid"] is True and m["solid_count"] == 1 and m["face_count"] == 6
    assert m["step_vs_analytic_volume_rel_error"] <= 1e-6
    assert m["step_vs_mesh_volume_rel_error"] <= 1e-5
    assert m["bbox_step_vs_mesh_max_error_mm"] <= 1e-3
    assert m["bbox_step_min_mm"] == pytest.approx([75.4629, -74.7513, 9.3232], abs=0.01)


def test_cylinder_fit_accepted_with_honest_tessellation_error(stl_set):
    r = analyze_mesh_bytes(stl_set["cyl"]["bytes"], stl_set["cyl"]["filename"])
    fit = r["fit"]
    assert fit["status"] == "fitted" and fit["fit_type"] == "cylinder"
    assert fit["confidence"] >= MIN_CONFIDENCE
    cyl = fit["parameters"]["cylinder"]
    assert cyl["radius_mm"] == pytest.approx(20.0, abs=1e-3)
    assert cyl["height_mm"] == pytest.approx(20.0, abs=1e-3)
    assert cyl["axis_unit"] == pytest.approx([0.0, 0.0, 1.0], abs=1e-9)
    assert cyl["center_mm"] == pytest.approx([0.0, 0.0, 0.0], abs=1e-3)
    cyl_diag = [c for c in fit["candidate_diagnostics"] if c["fit_type"] == "cylinder"]
    assert len(cyl_diag) == 1 and cyl_diag[0]["accepted"] is True
    mt = cyl_diag[0]["metrics"]
    assert mt["normal_area_fraction"] == pytest.approx(1.0, abs=1e-9)
    assert mt["max_radial_residual_mm"] <= 1e-3
    assert mt["rms_radial_residual_mm"] <= 1e-3
    assert mt["lateral_angular_gap_deg"] <= 30.0
    assert mt["cap_flatness_max_mm"] <= 1e-3
    # STL 内接多边形必然略小于解析圆柱：如实报告正误差且 ≤ 0.5% 门禁
    assert 0.0 < mt["volume_relative_error"] <= CYL_MAX_VOLUME_REL_ERR
    assert mt["bbox_max_error_mm"] <= 0.05
    assert fit["errors"]["volume_relative_error"] == pytest.approx(mt["volume_relative_error"], abs=1e-12)
    # box 候选因只有 1 个平面法向簇被拒
    box_c = [c for c in fit["candidate_diagnostics"] if c["fit_type"] == "box"][0]
    assert box_c["accepted"] is False
    assert box_c["rejection_reasons"] == ["no_three_orthogonal_plane_directions"]
    # 网格体积 < 解析体积
    assert r["health"]["volume_mm3"] < cyl["volume_mm3"]


def test_cylinder_step_export_readback_is_real_analytic_brep(stl_set, tmp_path):
    fit = analyze_mesh_bytes(stl_set["cyl"]["bytes"], stl_set["cyl"]["filename"])["fit"]
    res = export_fitted_step(fit, out_path=tmp_path / "cyl_fitted.step")
    m = res["metrics"]
    assert m["step_header_ok"] is True and m["is_valid"] is True
    assert m["solid_count"] == 1 and m["face_count"] == 3
    assert m["face_geom_types"] == ["CYLINDER", "PLANE"]
    # STEP 是解析圆柱：对解析拟合体积误差 ~1e-9，对三角网格体积误差 = STL 弦高误差（~0.04%）
    assert m["step_vs_analytic_volume_rel_error"] <= 1e-7
    assert 0.0 < m["step_vs_mesh_volume_rel_error"] <= CYL_MAX_VOLUME_REL_ERR
    assert m["bbox_step_vs_analytic_max_error_mm"] <= 1e-5
    assert 0.0 < m["bbox_step_vs_mesh_max_error_mm"] <= 0.05
    assert m["bbox_step_size_mm"] == pytest.approx([40.0, 40.0, 20.0], abs=1e-4)


def test_rotated_translated_cylinder_fit_and_step(stl_set, tmp_path):
    fit = analyze_mesh_bytes(stl_set["cyl_rot"]["bytes"], stl_set["cyl_rot"]["filename"])["fit"]
    assert fit["status"] == "fitted" and fit["fit_type"] == "cylinder"
    cyl = fit["parameters"]["cylinder"]
    assert cyl["radius_mm"] == pytest.approx(20.0, abs=2e-3)
    assert cyl["height_mm"] == pytest.approx(20.0, abs=2e-3)
    assert np.linalg.norm(cyl["axis_unit"]) == pytest.approx(1.0, abs=1e-6)
    assert abs(cyl["axis_unit"][2]) < 0.9  # 轴确实不再与世界 Z 平行
    assert cyl["center_mm"] == pytest.approx([-10.0, 20.0, 15.0], abs=0.05)
    res = export_fitted_step(fit, out_path=tmp_path / "cyl_rot.step")
    m = res["metrics"]
    assert m["face_count"] == 3 and m["face_geom_types"] == ["CYLINDER", "PLANE"]
    assert m["is_valid"] is True and m["solid_count"] == 1
    assert m["step_vs_analytic_volume_rel_error"] <= 1e-6
    assert 0.0 < m["step_vs_mesh_volume_rel_error"] <= CYL_MAX_VOLUME_REL_ERR
    assert m["bbox_step_vs_mesh_max_error_mm"] <= 0.05


# =========================================================================== #
# 4) 诚实拒收：P01 / P02 / P03 真实 STL
# =========================================================================== #
def _assert_unsupported_common(r: dict):
    fit = r["fit"]
    assert fit["status"] == "unsupported"
    assert fit["fit_type"] == "unsupported"
    assert fit["reason"] == "freeform_or_insufficient_confidence"
    assert fit["parameters"] is None and fit["errors"] is None
    diags = fit["candidate_diagnostics"]
    assert diags, "candidate diagnostics must explain why the part was rejected"
    assert all(d["accepted"] is False for d in diags)
    assert all(d["rejection_reasons"] for d in diags)
    assert fit["confidence"] < MIN_CONFIDENCE
    with pytest.raises(MeshReverseError) as exc:
        export_fitted_step(fit)
    assert exc.value.code == "FIT_NOT_ACCEPTED" and exc.value.status_code == 422


def test_p01_real_stl_honestly_unsupported(part_runs):
    run = part_runs["P01"]
    r = analyze_mesh_file(run.build["stl_path"])
    h = r["health"]
    assert h["watertight"] is True and h["winding_consistent"] is True
    assert h["boundary_edge_count"] == 0 and h["non_manifold_edge_count"] == 0
    assert h["genus"] == 4  # 4 个通孔
    assert h["face_count"] > 100
    assert h["bbox"]["size_mm"] == pytest.approx(ANALYTIC_BBOX_MM["P01"], abs=0.1)
    assert h["volume_mm3"] == pytest.approx(run.measurement["volume"], rel=0.002)
    _assert_unsupported_common(r)

    fit = r["fit"]
    box_c = [c for c in fit["candidate_diagnostics"] if c["fit_type"] == "box"][0]
    assert box_c["accepted"] is False
    assert "normal_area_fraction_below_gate" in box_c["rejection_reasons"]
    assert "volume_relative_error_above_gate" in box_c["rejection_reasons"]
    assert box_c["metrics"]["normal_area_fraction"] < BOX_MIN_NORMAL_AREA_FRACTION  # ~0.943（孔壁+圆角）
    assert box_c["metrics"]["volume_relative_error"] > BOX_MAX_VOLUME_REL_ERR  # ~2.3%（4 孔+圆角）
    assert box_c["parameters"]["size_mm"] == pytest.approx([100.0, 60.0, 8.0], abs=0.1) or sorted(
        box_c["parameters"]["size_mm"]
    ) == pytest.approx([8.0, 60.0, 100.0], abs=0.1)
    cyl_cs = [c for c in fit["candidate_diagnostics"] if c["fit_type"] == "cylinder"]
    assert cyl_cs and all(c["accepted"] is False for c in cyl_cs)
    assert any("max_radial_residual_above_gate" in c["rejection_reasons"] for c in cyl_cs)
    # 关键诚实点：孔与圆角的横向顶点都落在上下表面 z=0/8，顶点到盒面残差可能为 0，
    # 但法向对齐面积占比与体积误差仍把它拦下 —— 不会因为残差 0 就误接受。
    assert box_c["metrics"]["max_vertex_residual_mm"] <= 0.05
    # 输出无本机路径
    assert str(run.artifact_dir) not in json.dumps(r, ensure_ascii=False)


def test_p02_real_stl_honestly_unsupported(part_runs):
    run = part_runs["P02"]
    r = analyze_mesh_file(run.build["stl_path"])
    h = r["health"]
    assert h["watertight"] is True and h["genus"] == 4
    assert h["bbox"]["size_mm"] == pytest.approx(ANALYTIC_BBOX_MM["P02"], abs=0.1)
    assert h["volume_mm3"] == pytest.approx(run.measurement["volume"], rel=0.002)
    _assert_unsupported_common(r)

    fit = r["fit"]
    box_c = [c for c in fit["candidate_diagnostics"] if c["fit_type"] == "box"][0]
    assert box_c["accepted"] is False
    assert box_c["metrics"]["normal_area_fraction"] < BOX_MIN_NORMAL_AREA_FRACTION
    assert box_c["metrics"]["max_vertex_residual_mm"] == pytest.approx(8.0, abs=0.2)  # L 形缺口内角距外盒面 8 mm
    assert box_c["metrics"]["volume_relative_error"] > 2.0  # 240000 vs ~64653 mm³
    for reason in (
        "normal_area_fraction_below_gate",
        "max_vertex_residual_above_gate",
        "rms_vertex_residual_above_gate",
        "volume_relative_error_above_gate",
    ):
        assert reason in box_c["rejection_reasons"]
    cyl_cs = [c for c in fit["candidate_diagnostics"] if c["fit_type"] == "cylinder"]
    assert cyl_cs and all(c["accepted"] is False for c in cyl_cs)
    assert str(run.artifact_dir) not in json.dumps(r, ensure_ascii=False)


def test_p03_real_stl_honestly_unsupported(part_runs):
    run = part_runs["P03"]
    r = analyze_mesh_file(run.build["stl_path"])
    h = r["health"]
    assert h["watertight"] is True and h["genus"] == 7  # 中心孔 + 6 螺栓孔
    assert h["bbox"]["size_mm"] == pytest.approx(ANALYTIC_BBOX_MM["P03"], abs=0.1)
    assert h["volume_mm3"] == pytest.approx(run.measurement["volume"], rel=0.002)
    _assert_unsupported_common(r)

    fit = r["fit"]
    # 所有面法向要么平行 Z（端面）要么垂直 Z（外圆/内孔/螺栓孔侧壁）→ 圆柱法向对齐 100% 通过，
    # 但多半径同轴导致径向残差 ~25 mm、体积误差 ~33% → 仍然诚实拒收
    box_c = [c for c in fit["candidate_diagnostics"] if c["fit_type"] == "box"][0]
    assert box_c["accepted"] is False
    assert box_c["rejection_reasons"] == ["no_three_orthogonal_plane_directions"]
    cyl_c = [c for c in fit["candidate_diagnostics"] if c["fit_type"] == "cylinder"]
    assert len(cyl_c) == 1 and cyl_c[0]["accepted"] is False
    assert cyl_c[0]["axis"] == pytest.approx([0.0, 0.0, 1.0], abs=1e-9)
    assert cyl_c[0]["metrics"]["normal_area_fraction"] == pytest.approx(1.0, abs=1e-9)
    assert cyl_c[0]["metrics"]["max_radial_residual_mm"] > 1.0
    assert cyl_c[0]["metrics"]["volume_relative_error"] > CYL_MAX_VOLUME_REL_ERR
    for reason in (
        "max_radial_residual_above_gate",
        "rms_radial_residual_above_gate",
        "volume_relative_error_above_gate",
    ):
        assert reason in cyl_c[0]["rejection_reasons"]
    assert str(run.artifact_dir) not in json.dumps(r, ensure_ascii=False)


def test_p01_p02_p03_all_honest_summary_table(part_runs):
    """汇总四项真实夹具的门禁指标，确保没有任何复杂件被捏成基本体。"""
    rows = {}
    for name in ("P01", "P02", "P03"):
        r = analyze_mesh_file(part_runs[name].build["stl_path"])
        fit = r["fit"]
        box = next((c for c in fit["candidate_diagnostics"] if c["fit_type"] == "box"), None)
        cyl = next((c for c in fit["candidate_diagnostics"] if c["fit_type"] == "cylinder"), None)
        rows[name] = {
            "status": fit["status"],
            "reason": fit["reason"],
            "box_frac": None if box is None or not box.get("metrics") else box["metrics"].get("normal_area_fraction"),
            "box_vol_err": None if box is None or not box.get("metrics") else box["metrics"].get("volume_relative_error"),
            "cyl_max_radial": None
            if cyl is None or not cyl.get("metrics")
            else cyl["metrics"].get("max_radial_residual_mm"),
        }
    assert all(v["status"] == "unsupported" for v in rows.values())
    assert all(v["reason"] == "freeform_or_insufficient_confidence" for v in rows.values())
    # 门禁指标确实越界（不是凭感觉拒收）
    assert rows["P01"]["box_frac"] is not None and rows["P01"]["box_frac"] < 0.995
    assert rows["P02"]["box_vol_err"] is not None and rows["P02"]["box_vol_err"] > 1.0
    assert rows["P03"]["cyl_max_radial"] is not None and rows["P03"]["cyl_max_radial"] > 10.0


# =========================================================================== #
# 5) 诚实拒收：自由曲面 / 扭曲 / 拓扑破损
# =========================================================================== #
def test_sphere_freeform_rejected_with_no_fake_fit(stl_set):
    r = analyze_mesh_bytes(stl_set["sphere"]["bytes"], stl_set["sphere"]["filename"])
    h, fit = r["health"], r["fit"]
    assert h["watertight"] is True and h["genus"] == 0
    assert h["volume_mm3"] == pytest.approx(32376.36, rel=0.02)
    _assert_unsupported_common(r)
    assert fit["confidence"] == 0.0
    types = [c["fit_type"] for c in fit["candidate_diagnostics"]]
    assert types == ["box", "cylinder"]
    assert fit["candidate_diagnostics"][0]["rejection_reasons"] == ["no_three_orthogonal_plane_directions"]
    assert fit["candidate_diagnostics"][1]["rejection_reasons"] == ["no_planar_axis_candidate"]


def test_noisy_cylinder_distorted_rejected(stl_set):
    r = analyze_mesh_bytes(stl_set["noisy_cyl"]["bytes"], stl_set["noisy_cyl"]["filename"])
    h, fit = r["health"], r["fit"]
    assert h["watertight"] is True  # 网格闭合，不是拓扑问题
    _assert_unsupported_common(r)
    cyl_c = [c for c in fit["candidate_diagnostics"] if c["fit_type"] == "cylinder"][0]
    assert cyl_c["accepted"] is False
    assert cyl_c["metrics"]["max_radial_residual_mm"] > 0.5  # 噪声幅值 0.8 mm
    for reason in (
        "max_radial_residual_above_gate",
        "rms_radial_residual_above_gate",
        "max_vertex_surface_residual_above_gate",
    ):
        assert reason in cyl_c["rejection_reasons"]


def test_open_mesh_rejected_as_not_watertight(stl_set):
    r = analyze_mesh_bytes(stl_set["open"]["bytes"], stl_set["open"]["filename"])
    h, fit = r["health"], r["fit"]
    assert h["watertight"] is False
    assert h["boundary_edge_count"] > 0
    assert fit["status"] == "unsupported" and fit["fit_type"] == "unsupported"
    assert fit["reason"] == "mesh_not_watertight"
    assert fit["candidate_diagnostics"] == [] and fit["parameters"] is None
    with pytest.raises(MeshReverseError) as exc:
        export_fitted_step(fit)
    assert exc.value.code == "FIT_NOT_ACCEPTED" and exc.value.details.get("reason") == "mesh_not_watertight"


def test_nonmanifold_mesh_rejected(stl_set):
    r = analyze_mesh_bytes(stl_set["nonmanifold"]["bytes"], stl_set["nonmanifold"]["filename"])
    h, fit = r["health"], r["fit"]
    assert h["non_manifold_edge_count"] >= 1
    assert h["watertight"] is False
    assert fit["status"] == "unsupported" and fit["reason"] == "mesh_non_manifold"
    assert fit["candidate_diagnostics"] == []


def test_inverted_winding_rejected_invalid_volume(stl_set):
    r = analyze_mesh_bytes(stl_set["inverted"]["bytes"], stl_set["inverted"]["filename"])
    h, fit = r["health"], r["fit"]
    assert h["signed_volume_mm3"] < 0 and h["volume_mm3"] > 0
    assert "negative_signed_volume" in h["issues"]
    assert fit["status"] == "unsupported" and fit["reason"] == "mesh_invalid_volume"


def test_multiple_components_rejected(stl_set):
    r = analyze_mesh_bytes(stl_set["two_components"]["bytes"], stl_set["two_components"]["filename"])
    h, fit = r["health"], r["fit"]
    assert h["connected_components"] == 2
    assert h["watertight"] is True
    assert fit["status"] == "unsupported" and fit["reason"] == "multiple_components"
    assert fit["candidate_diagnostics"] == []


# =========================================================================== #
# 6) 读入错误 / OBJ / 3MF 真实字节
# =========================================================================== #
def test_load_and_format_errors_structured(stl_set, tmp_path):
    with pytest.raises(MeshReverseError) as e:
        analyze_mesh_bytes(b"", "empty.stl")
    assert e.value.code == "EMPTY_FILE" and e.value.status_code == 422

    with pytest.raises(MeshReverseError) as e:
        analyze_mesh_bytes(stl_set["box"]["bytes"], "part.STEP")
    assert e.value.code == "UNSUPPORTED_FORMAT" and e.value.status_code == 422

    with pytest.raises(MeshReverseError) as e:
        analyze_mesh_bytes(stl_set["box"]["bytes"], "noext")
    assert e.value.code == "UNSUPPORTED_FORMAT"

    with pytest.raises(MeshReverseError) as e:
        analyze_mesh_bytes(stl_set["box"]["bytes"], "box.stl", max_bytes=10)
    assert e.value.code == "FILE_TOO_LARGE" and e.value.status_code == 413

    with pytest.raises(MeshReverseError) as e:
        analyze_mesh_bytes(b"this is definitely not a mesh file", "garbage.stl")
    assert e.value.code in {"MESH_LOAD_FAILED", "EMPTY_MESH", "INVALID_MESH"} and e.value.status_code == 422

    missing = tmp_path / "secret_dir_xyz" / "nope.stl"
    with pytest.raises(MeshReverseError) as e:
        load_mesh_file(missing)
    assert e.value.code == "FILE_NOT_FOUND" and e.value.status_code == 404
    assert "secret_dir_xyz" not in e.value.message and "secret_dir_xyz" not in json.dumps(e.value.to_dict())

    assert SUPPORTED_MESH_SUFFIXES == (".stl", ".obj", ".3mf")


def test_obj_and_3mf_real_bytes_load_and_fit(stl_set):
    r_obj = analyze_mesh_bytes(stl_set["obj_bytes"], "box.obj")
    assert r_obj["source"]["format"] == "obj" and r_obj["source"]["basename"] == "box.obj"
    assert r_obj["health"]["watertight"] is True  # OBJ 的 v/vn 顶点副本已按坐标焊合
    assert r_obj["health"]["face_count"] == 12 and r_obj["health"]["vertex_count"] == 8
    assert r_obj["fit"]["status"] == "fitted" and r_obj["fit"]["fit_type"] == "box"
    assert r_obj["fit"]["confidence"] == 1.0

    raw3 = stl_set["3mf_bytes"]
    # trimesh 的 3MF 读入依赖可选 XML 后端 lxml（不在 pyproject 运行时依赖里）；
    # 缺失时诚实 skip（与 tests/unit/test_c2_export_formats.py::test_3mf_trimesh_crossread 同口径）。
    import importlib.util

    if importlib.util.find_spec("lxml") is None:
        pytest.skip("trimesh 3MF loader needs optional lxml which is not installed")
    r_3mf = analyze_mesh_bytes(raw3, "box.3mf")
    assert r_3mf["source"]["format"] == "3mf" and r_3mf["source"]["bytes"] == len(raw3)
    assert r_3mf["health"]["watertight"] is True and r_3mf["health"]["face_count"] == 12
    assert r_3mf["fit"]["status"] == "fitted" and r_3mf["fit"]["fit_type"] == "box"
    assert r_3mf["fit"]["parameters"]["box"]["size_mm"][0] == pytest.approx(10.0, abs=1e-6) or sorted(
        r_3mf["fit"]["parameters"]["box"]["size_mm"]
    ) == pytest.approx([10.0, 30.0, 40.0], abs=1e-6)


def test_inspect_mesh_accepts_raw_arrays_and_rejects_bad_shapes():
    v = np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1]], dtype=float)
    f = np.array([[0, 2, 1], [0, 1, 3], [1, 2, 3], [2, 0, 3]])
    h = inspect_mesh(v, f)
    assert h["watertight"] is True and h["genus"] == 0
    assert h["volume_mm3"] == pytest.approx(1.0 / 6.0, abs=1e-5)
    with pytest.raises(MeshReverseError):
        inspect_mesh(v, np.array([[0, 1]], dtype=int))


# =========================================================================== #
# 7) 纯 Python 入口 & 独立 FastAPI 路由
# =========================================================================== #
def test_python_entry_include_step_true_false_and_refusal(stl_set):
    res = reverse_analyze_bytes(stl_set["box"]["bytes"], "box.stl")
    assert res["analysis"]["fit"]["status"] == "fitted"
    assert res["step"] == {"exported": False, "reason": "include_step_not_requested"}

    res2 = reverse_analyze_bytes(
        stl_set["box"]["bytes"], "box.stl", include_step=True, return_step_base64=True
    )
    assert res2["step"]["exported"] is True
    assert res2["step"]["metrics"]["face_geom_types"] == ["PLANE"]
    decoded = base64.b64decode(res2["step"]["step_base64"])
    assert decoded.lstrip().startswith(b"ISO-10303-21")

    res_cyl = reverse_analyze_bytes(
        stl_set["cyl"]["bytes"], "cyl.stl", include_step=True, return_step_base64=False
    )
    assert res_cyl["step"]["exported"] is True
    assert "step_base64" not in res_cyl["step"]
    assert set(res_cyl["step"]["metrics"]["face_geom_types"]) == {"CYLINDER", "PLANE"}

    with pytest.raises(MeshReverseError) as exc:
        reverse_analyze_bytes(stl_set["sphere"]["bytes"], "sphere.stl", include_step=True)
    assert exc.value.code == "FIT_NOT_ACCEPTED" and exc.value.status_code == 422
    assert exc.value.details.get("reason") == "freeform_or_insufficient_confidence"

    with pytest.raises(MeshReverseError) as exc2:
        reverse_analyze_bytes(stl_set["open"]["bytes"], "open.stl", include_step=True)
    assert exc2.value.code == "FIT_NOT_ACCEPTED"
    assert exc2.value.details.get("reason") == "mesh_not_watertight"


@pytest.fixture()
def api_client():
    app = FastAPI()
    app.include_router(build_reverse_router())
    return TestClient(app)


def test_api_capabilities_and_analyze_positive(api_client, stl_set, part_runs):
    r = api_client.get("/api/v2/reverse/capabilities")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["module"] == MODULE_NAME
    assert body["read_only"] is True and body["mounted_in_server"] is False
    assert body["operations"]["image_to_mesh"]["status"] == "unavailable"
    assert f"{ROUTER_PREFIX}/analyze" in json.dumps(body)

    b64 = base64.b64encode(stl_set["box"]["bytes"]).decode("ascii")
    r = api_client.post(
        "/api/v2/reverse/analyze",
        json={"filename": "box.stl", "mesh_base64": b64, "include_step": True, "return_step_base64": True},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["module"] == MODULE_NAME
    result = body["result"]
    assert result["read_only"] is True
    assert result["analysis"]["health"]["watertight"] is True
    assert result["analysis"]["fit"]["status"] == "fitted"
    assert result["analysis"]["fit"]["fit_type"] == "box"
    assert result["step"]["exported"] is True
    assert base64.b64decode(result["step"]["step_base64"]).lstrip().startswith(b"ISO-10303-21")
    assert str(stl_set["dir"]) not in r.text

    # 真 P01 经 HTTP 上传 → 200 unsupported（不是错误，是诚实结论）
    p01_bytes = Path(part_runs["P01"].build["stl_path"]).read_bytes()
    rp = api_client.post(
        "/api/v2/reverse/analyze",
        json={"filename": "P01.stl", "mesh_base64": base64.b64encode(p01_bytes).decode("ascii")},
    )
    assert rp.status_code == 200
    fp = rp.json()["result"]["analysis"]["fit"]
    assert fp["status"] == "unsupported" and fp["reason"] == "freeform_or_insufficient_confidence"
    assert rp.json()["result"]["step"] == {"exported": False, "reason": "include_step_not_requested"}
    assert str(part_runs["P01"].artifact_dir) not in rp.text


def test_api_analyze_negative_cases(api_client, stl_set, monkeypatch):
    b64_box = base64.b64encode(stl_set["box"]["bytes"]).decode("ascii")
    b64_sph = base64.b64encode(stl_set["sphere"]["bytes"]).decode("ascii")

    # 拟合未接受却要求导出 STEP → 422 FIT_NOT_ACCEPTED
    r = api_client.post(
        "/api/v2/reverse/analyze",
        json={"filename": "sphere.stl", "mesh_base64": b64_sph, "include_step": True},
    )
    assert r.status_code == 422
    err = r.json()
    assert err["ok"] is False and err["module"] == MODULE_NAME
    assert err["error"]["code"] == "FIT_NOT_ACCEPTED"
    assert err["error"]["reason"] == "freeform_or_insufficient_confidence"

    # 非法 base64
    r = api_client.post("/api/v2/reverse/analyze", json={"filename": "box.stl", "mesh_base64": "@@not-base64@@"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_BASE64"

    # 不支持的格式
    r = api_client.post("/api/v2/reverse/analyze", json={"filename": "part.step", "mesh_base64": b64_box})
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNSUPPORTED_FORMAT"

    # 空/残缺请求体 → pydantic 422
    r = api_client.post("/api/v2/reverse/analyze", json={"filename": "box.stl"})
    assert r.status_code == 422
    r = api_client.post("/api/v2/reverse/analyze", json={"mesh_base64": b64_box})
    assert r.status_code == 422

    # 超限（monkeypatch base64 字符上限以低成本触发 413）
    import ais.api_reverse as api_reverse

    monkeypatch.setattr(api_reverse, "_MAX_BASE64_CHARS", 8)
    r = api_client.post("/api/v2/reverse/analyze", json={"filename": "box.stl", "mesh_base64": b64_box})
    assert r.status_code == 413 and r.json()["error"]["code"] == "FILE_TOO_LARGE"


# =========================================================================== #
# 8) 零新依赖 / 零外呼 / 文件卫生 / 受保护文件
# =========================================================================== #
def test_new_modules_use_only_existing_dependencies_and_no_network(stl_set):
    allowed_top = {
        "__future__",
        "base64",
        "binascii",
        "dataclasses",
        "hashlib",
        "io",
        "json",
        "math",
        "os",
        "pathlib",
        "tempfile",
        "typing",
        "collections",
        "re",
        "numpy",
        "trimesh",
        "build123d",
        "fastapi",
        "pydantic",
        "starlette",
        "ais",
    }
    forbidden = {"torch", "torchvision", "scipy", "sklearn", "open3d", "trimesh_helpers", "requests", "httpx", "boto3", "cv2"}
    files = [
        REPO_ROOT / "ais" / "reverse" / "__init__.py",
        REPO_ROOT / "ais" / "reverse" / "mesh_to_cad.py",
        REPO_ROOT / "ais" / "api_reverse.py",
    ]
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                assert name not in forbidden, f"{path.name} imports forbidden dependency {name}"
                assert name in allowed_top, f"{path.name} imports unexpected top-level module {name}"

    # 零网络：拦截 socket 后 analyze / export 仍正常工作
    real_socket = socket.socket

    class _BlockedSocket(real_socket):
        def __init__(self, *args, **kwargs):
            raise AssertionError("network access attempted during C4 offline analysis")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(socket, "socket", _BlockedSocket)
    try:
        r = analyze_mesh_bytes(stl_set["box"]["bytes"], "box.stl")
        assert r["fit"]["status"] == "fitted"
        r2 = analyze_mesh_bytes(stl_set["cyl"]["bytes"], "cyl.stl")
        assert r2["fit"]["status"] == "fitted"
        ex = export_fitted_step(r["fit"])
        assert ex["metrics"]["is_valid"] is True
    finally:
        monkeypatch.undo()
    assert socket.socket is real_socket


def test_new_files_have_no_local_paths_or_secrets():
    files = [
        REPO_ROOT / "ais" / "reverse" / "__init__.py",
        REPO_ROOT / "ais" / "reverse" / "mesh_to_cad.py",
        REPO_ROOT / "ais" / "api_reverse.py",
        REPO_ROOT / "tests" / "unit" / "test_c4_mesh_to_cad.py",
        REPO_ROOT / "docs" / "C4_IMG2MESH_AND_MESH2CAD_REPORT.md",
    ]
    # 用拼接避免测试文件自身命中这些字面量
    forbidden_literals = [
        "/work" + "space",
        "/ho" + "me/",
        "/Us" + "ers/",
        ".scra" + "tch",
        "C:\\Us" + "ers",
        "/ro" + "ot/",
        "/tm" + "p/",
    ]
    secret_re = re.compile(r"(sk-[A-Za-z0-9]{12,}|Bearer\s+[A-Za-z0-9._-]{12,}|AIza[0-9A-Za-z_-]{20,})")
    for path in files:
        text = path.read_text(encoding="utf-8")
        for bad in forbidden_literals:
            assert bad not in text, f"{path.name} contains forbidden local path marker {bad!r}"
        assert not secret_re.search(text), f"{path.name} contains a secret-like token"


def test_protected_files_and_server_py_zero_byte_diff():
    try:
        which = subprocess.run(
            ["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20
        )
    except Exception:  # pragma: no cover
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")
    diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", *PROTECTED_FILES],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"C4 must leave protected files byte-identical: {diff.stdout}"
    status = subprocess.run(
        ["git", "status", "--porcelain", "--", *PROTECTED_FILES],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert status.returncode == 0 and status.stdout.strip() == "", status.stdout
    # C5 + C6 + C7 + D2/D3/D4/D7（后续棒，神里绫华 #608 批准，与 C3 同口径）：ais/server.py 单列为「只增不删、最多 +21 行」
    # （C5 挂载 /api/v2/engines/*、C6 挂载 /api/v2/projects/*、C7 挂载 /api/v2/connector/*、D2/D3/D4/D7 挂载 /api/v2/{prompt-eng,export-d3,docs,advanced}/*：每棒 3 行 = 21 行）；
    # 11 个受保护文件仍严格 0 字节。
    server_diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", "ais/server.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert server_diff.returncode == 0, server_diff.stderr
    if server_diff.stdout.strip():
        added_s, deleted_s, _rest = server_diff.stdout.strip().split("\t", 2)
        assert int(deleted_s) == 0, f"ais/server.py deleted lines vs {BASE_COMMIT}: {server_diff.stdout}"
        assert int(added_s) <= 21, f"ais/server.py added more than the allowed 21 mount lines (C5 + C6 + C7 + D2~D7): {server_diff.stdout}"


def test_report_and_progress_documents_are_honest():
    report = (REPO_ROOT / "docs" / "C4_IMG2MESH_AND_MESH2CAD_REPORT.md").read_text(encoding="utf-8")
    for token in (
        "TripoSR",
        "InstantMesh",
        "TRELLIS",
        "Hunyuan3D",
        "SF3D",
        "BRepBuilderAPI_Sewing",
        "P01",
        "P02",
        "P03",
        "unsupported",
        "freeform_or_insufficient_confidence",
        "外观概念网格",
        "精密机械 CAD",
        "未安装",
        "待联网复核",
    ):
        assert token in report, f"research report missing required token: {token}"
    # 报告声明零新依赖 / 未花钱 / 未安装模型
    assert "零新依赖" in report and "未调用付费 API" in report

    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    c4_line = next((ln for ln in progress if "C4" in ln and "feat/c4-img2mesh-feasibility" in ln), "")
    assert c4_line, "docs/PROGRESS.md missing C4 line"
    assert "unsupported" in c4_line and "ais/reverse/mesh_to_cad.py" in c4_line
    assert "/work" + "space" not in c4_line and ".scra" + "tch" not in c4_line
