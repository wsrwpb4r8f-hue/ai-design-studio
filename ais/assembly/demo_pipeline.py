"""选项 B 第七棒：3 件同轴装配体端到端串联示例（一条命令串联 5 个既有/新增真实能力）。

装配体（全部复用 ``ais/templates`` 的真实参数化模板 + ``build123d`` 真建模）：

  * ``housing_pillow`` —— ``bearing_housing_pillow`` 轴承座/枕座（Q235 钢），轴承孔 Ø20.02 mm 沿 Y 向；
  * ``flange_bushing`` —— ``bushing_flanged`` 带法兰衬套（C360 黄铜），外径 Ø20.00 mm / 内孔 Ø12.00 mm，
    绕 X 轴 −90° 使轴线从局部 Z 转到世界 +Y，法兰贴轴承座一侧端面（预留 0.10 mm 轴向间隙）；
  * ``stepped_shaft`` —— ``shaft_stepped`` 三段阶梯轴（304 不锈钢），轴颈 Ø11.98 mm / 总长 78 mm，
    与衬套同轴同向装入（轴颈在衬套内孔中）。

设计间隙（写入几何参数，真实 B-rep 实测）：
  * 衬套外径 Ø20.00 ↔ 轴承座孔 Ø20.02 → 直径间隙 0.02 mm（半径 0.01 mm，B-rep 判 ``contact``）；
  * 轴颈 Ø11.98 ↔ 衬套内孔 Ø12.00 → 直径间隙 0.02 mm（半径 0.01 mm，B-rep 判 ``contact``）；
  * 轴中段 Ø8.0 穿过轴承座剩余轴孔 → 半径间隙 ≈4 mm（B-rep 判 ``clear``）。

一条命令（``python -m ais.assembly.demo_pipeline [--output-dir DIR]``）依次串联：

  1. 既有 ``ais.assembly.interference.check_interference``：真实 AABB 预筛 + OCCT B-rep 布尔求交 /
     BRepExtrema 最小距离（3 对全部执行精确阶段）；
  2. 既有 ``ais.assembly.bom.build_bom``：真实体积 × 材料密度库 → 质量、总重与 CSV；
  3. 新增 ``ais.assembly.tolerance.analyze_tolerance_stack``：轴颈-衬套孔、衬套外径-轴承座孔两条
     1D 尺寸链的 Worst-Case 极值法 + RSS 统计法分析，并核对真实几何实测间隙是否落在公差带内；
  4. 既有 ``ais.render``：棚拍场景 + ``exploded_view_animation`` 爆炸图轨迹 + 确定性 Blender 导出包
     （``export_blender_bundle_bytes``，``dry_run=true, executed=false``，内嵌 3 个真实 GLB）；
  5. 既有 ``ais.export.glb.export_glb_from_step``：3 个真实 STEP → GLB，逐字节校验 ``glTF`` magic、
     version=2 与总长。

诚实边界：本模块不执行 Blender、不产生任何渲染图像/视频；Blender 包只做 dry-run 生成（脚本已
``ast.parse`` 校验）。所有数值来自真实 build123d/OCCT 几何与模板参数，绝不编造。
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import math
import struct
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from ais.assembly.bom import bom_to_csv, bom_to_json, build_bom
from ais.assembly.interference import check_interference
from ais.assembly.tolerance import (
    ISO_286_SOURCE_NOTE,
    ToleranceDimension,
    analyze_tolerance_stack,
    get_iso_fit,
)
from ais.export.glb import GLB_VERSION, export_glb_from_step
from ais.render.animation import evaluate_track, exploded_view_animation, summarize_tracks, validate_tracks
from ais.render.blender_export import (
    ZIP_ASSETS_PREFIX,
    ZIP_MANIFEST_NAME,
    ZIP_README_NAME,
    ZIP_SCRIPT_NAME,
    export_blender_bundle_bytes,
)
from ais.render.scene import SceneAsset, make_studio_scene
from ais.templates.builders import build_template, export_step_bytes

DEMO_SCHEMA_VERSION = "1.0"
DEMO_MODULE = "assembly_demo_pipeline"
DEMO_TITLE = "B 第七棒：轴承座 + 带法兰衬套 + 阶梯轴 3 件同轴装配体端到端串联示例"
DEMO_DISCLAIMER = (
    "所有几何来自 build123d/OCCT 真建模与真实 STEP/GLB 字节；干涉/间隙来自真实 B-rep 求交与最小距离；"
    "BOM 质量 = 实测体积 × 材料典型参考密度；公差链为纯数学 Worst-Case + RSS 参考计算；"
    "Blender 工程包为 dry-run 生成（未执行 Blender、无渲染图像/视频）。"
)

# --------------------------------------------------------------------------- #
# 固定演示参数（真实模板参数；设计间隙直接体现在几何参数中）
# --------------------------------------------------------------------------- #
HOUSING_PARAMS: dict[str, float] = {
    "length": 120.0,
    "width": 50.0,
    "base_t": 10.0,
    "housing_d": 40.0,
    "housing_w": 25.0,
    "embed": 2.0,
    "bore_d": 20.02,  # 与衬套 od=20.00 构成 0.02 mm 直径设计间隙（半径 0.01 mm）
    "bolt_d": 8.0,
    "bolt_inset": 15.0,
}
BUSHING_PARAMS: dict[str, float] = {
    "flange_d": 28.0,
    "flange_t": 3.0,
    "od": 20.0,
    "length": 28.0,
    "bore_d": 12.0,
}
SHAFT_PARAMS: dict[str, float] = {
    "d1": 11.98,  # 轴颈，与衬套内孔 bore_d=12.00 构成 0.02 mm 直径设计间隙（半径 0.01 mm）
    "l1": 28.0,
    "d2": 8.0,
    "l2": 30.0,
    "d3": 6.0,
    "l3": 20.0,
    "chamfer": 0.5,
}

# 装配位姿（mm / deg）：rotation_deg=[-90,0,0] 把零件局部 +Z 轴旋到世界 +Y 轴（Rx(-90)：y'=z, z'=-y）
# 轴承座：原点 (0,0,0)，轴承孔轴线 x=60, z=28, y∈[12.5,37.5]
# 衬套 / 阶梯轴：轴线放在 (x=60, z=28)，起点 y=9.40（法兰 y∈[9.40,12.40]，距轴承座端面 0.10 mm）
AXIS_X_MM = 60.0
AXIS_Z_MM = 28.0
AXIS_START_Y_MM = 9.40
ROT_X_MINUS_90 = [-90.0, 0.0, 0.0]

PART_SPECS: list[dict[str, Any]] = [
    {
        "part_id": "housing_pillow",
        "template_id": "bearing_housing_pillow",
        "name": "轴承座（枕座）",
        "name_en": "Pillow block housing",
        "part_number": "B7-01",
        "material_id": "steel_q235",
        "glb_material": "steel_q235",
        "params": HOUSING_PARAMS,
        "translation_mm": [0.0, 0.0, 0.0],
        "rotation_deg": [0.0, 0.0, 0.0],
        "spec_notes": "轴承孔 Ø20.02 mm；安装孔 2×Ø8",
    },
    {
        "part_id": "flange_bushing",
        "template_id": "bushing_flanged",
        "name": "带法兰衬套",
        "name_en": "Flanged bushing",
        "part_number": "B7-02",
        "material_id": "brass_c360",
        "glb_material": "brass_c360",
        "params": BUSHING_PARAMS,
        "translation_mm": [AXIS_X_MM, AXIS_START_Y_MM, AXIS_Z_MM],
        "rotation_deg": ROT_X_MINUS_90,
        "spec_notes": "外径 Ø20.00 / 内孔 Ø12.00；法兰 Ø28×3",
    },
    {
        "part_id": "stepped_shaft",
        "template_id": "shaft_stepped",
        "name": "三段阶梯轴",
        "name_en": "Stepped shaft",
        "part_number": "B7-03",
        "material_id": "steel_304",
        "glb_material": "steel_304",
        "params": SHAFT_PARAMS,
        "translation_mm": [AXIS_X_MM, AXIS_START_Y_MM, AXIS_Z_MM],
        "rotation_deg": ROT_X_MINUS_90,
        "spec_notes": "轴颈 Ø11.98（l=28）；中段 Ø8.0；小端 Ø6.0；端部 C0.5",
    },
]

# 爆炸图位移（场景单位为米；方向向量仅取方向，由 explode 函数归一化）
EXPLODE_SPECS: list[dict[str, Any]] = [
    {"asset_id": "housing_pillow", "direction": (0.0, 0.0, -1.0), "distance": 0.04},
    {"asset_id": "flange_bushing", "direction": (0.0, -1.0, 0.0), "distance": 0.06},
    {"asset_id": "stepped_shaft", "direction": (0.0, 1.0, 0.0), "distance": 0.06},
]

EXPLODE_START_FRAME = 1
EXPLODE_END_FRAME = 48
SCENE_MM_TO_M = 0.001

# 公差链目标间隙（直径间隙，mm）：
#   * 轴颈-衬套孔：控制最小油膜/装配间隙 ≥ 0.0035，最大 ≤ 0.026
#   * 衬套外径-轴承座孔：控制 ≥ 0.004，最大 ≤ 0.04
TARGET_SHAFT_BUSHING_MM = (0.0035, 0.026)
TARGET_BUSHING_HOUSING_MM = (0.004, 0.04)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _round(x: float, nd: int = 6) -> float:
    v = round(float(x), nd)
    return 0.0 if v == 0 else v


def _within(value: float, lo: float, hi: float, eps: float = 1e-12) -> bool:
    return (lo - eps) <= value <= (hi + eps)


# --------------------------------------------------------------------------- #
# 公差链定义（直接来自上述真实几何命名参数）
# --------------------------------------------------------------------------- #
def demo_tolerance_stacks() -> dict[str, Any]:
    """两条真实轴-孔-轴承座 1D/RSS 尺寸链（公差带取自 ISO 286 H7/h6 公开常用参考值）。

    * 轴颈-衬套孔 Ø12（H7/h6 @ >10–18 mm）：孔 Ø12.000 +0.018/0，轴颈 Ø12.000 0/−0.011；
      名义直径间隙 0，公差带中值 0.0145（非对称偏心偏移被保留）；
    * 衬套外径-轴承座孔 Ø20（H7/h6 @ >18–30 mm）：孔 Ø20.000 +0.021/0，衬套外径 Ø20.000 0/−0.013；
      名义直径间隙 0，公差带中值 0.0170。
    """
    fit_12 = get_iso_fit("H7/h6", 12.0)
    fit_20 = get_iso_fit("H7/h6", 20.0)
    bore_12_plus = fit_12["hole_es_um"] / 1000.0
    shaft_12_minus = abs(fit_12["shaft_ei_um"]) / 1000.0
    bore_20_plus = fit_20["hole_es_um"] / 1000.0
    od_20_minus = abs(fit_20["shaft_ei_um"]) / 1000.0

    shaft_bushing = analyze_tolerance_stack(
        [
            ToleranceDimension(
                name="bushing_bore_d", nominal_mm=12.0, plus_tol_mm=bore_12_plus, minus_tol_mm=0.0,
                sign=1, distribution="normal",
            ),
            ToleranceDimension(
                name="shaft_journal_d1", nominal_mm=12.0, plus_tol_mm=0.0, minus_tol_mm=shaft_12_minus,
                sign=-1, distribution="normal",
            ),
        ],
        target_min_mm=TARGET_SHAFT_BUSHING_MM[0],
        target_max_mm=TARGET_SHAFT_BUSHING_MM[1],
        sigma_level=3.0,
    )
    bushing_housing = analyze_tolerance_stack(
        [
            ToleranceDimension(
                name="housing_bore_d", nominal_mm=20.0, plus_tol_mm=bore_20_plus, minus_tol_mm=0.0,
                sign=1, distribution="normal",
            ),
            ToleranceDimension(
                name="bushing_od", nominal_mm=20.0, plus_tol_mm=0.0, minus_tol_mm=od_20_minus,
                sign=-1, distribution="normal",
            ),
        ],
        target_min_mm=TARGET_BUSHING_HOUSING_MM[0],
        target_max_mm=TARGET_BUSHING_HOUSING_MM[1],
        sigma_level=3.0,
    )
    return {
        "shaft_bushing_diametral_clearance": {
            **shaft_bushing,
            "chain_id": "shaft_bushing_diametral_clearance",
            "nominal_diameter_mm": 12.0,
            "iso_fit_reference": {
                "fit": fit_12["fit"],
                "diameter_step": fit_12["diameter_step"],
                "clearance_min_um": fit_12["clearance_min_um"],
                "clearance_max_um": fit_12["clearance_max_um"],
                "source_note": ISO_286_SOURCE_NOTE,
            },
            "built_geometry_actual_clearance_mm": _round(BUSHING_PARAMS["bore_d"] - SHAFT_PARAMS["d1"]),
        },
        "bushing_housing_diametral_clearance": {
            **bushing_housing,
            "chain_id": "bushing_housing_diametral_clearance",
            "nominal_diameter_mm": 20.0,
            "iso_fit_reference": {
                "fit": fit_20["fit"],
                "diameter_step": fit_20["diameter_step"],
                "clearance_min_um": fit_20["clearance_min_um"],
                "clearance_max_um": fit_20["clearance_max_um"],
                "source_note": ISO_286_SOURCE_NOTE,
            },
            "built_geometry_actual_clearance_mm": _round(HOUSING_PARAMS["bore_d"] - BUSHING_PARAMS["od"]),
        },
    }


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def run_demo_pipeline(output_dir: str | Path | None = None) -> dict[str, Any]:
    """一条命令串联 5 个阶段；返回 JSON 可序列化完整报告（同时写 report.json 到输出目录）。"""
    out = Path(output_dir) if output_dir is not None else Path(tempfile.mkdtemp(prefix="ais_b7_demo_"))
    out.mkdir(parents=True, exist_ok=True)
    artifacts: list[dict[str, Any]] = []

    # ---- 阶段 0：真实 build123d 建模 → STEP 字节 --------------------------
    step_bytes: dict[str, bytes] = {}
    step_paths: dict[str, Path] = {}
    part_rows: list[dict[str, Any]] = []
    for spec in PART_SPECS:
        pid = spec["part_id"]
        tpl = build_template(spec["template_id"], spec["params"])
        if not tpl.get("ok"):
            err = tpl.get("error") or {}
            raise RuntimeError(
                f"template {spec['template_id']!r} failed to build: {err.get('code')}: {err.get('message')}"
            )
        data = export_step_bytes(spec["template_id"], spec["params"])
        if not data.startswith(b"ISO-10303-21"):
            raise RuntimeError(f"STEP export for {pid!r} did not produce ISO-10303-21 bytes")
        fname = f"{pid}.step"
        path = out / fname
        path.write_bytes(data)
        step_bytes[pid] = data
        step_paths[pid] = path
        artifacts.append({"kind": "step", "part_id": pid, "filename": fname, "bytes": len(data), "sha256": _sha256(data)})
        part_rows.append(
            {
                "part_id": pid,
                "name": spec["name"],
                "name_en": spec["name_en"],
                "part_number": spec["part_number"],
                "template_id": spec["template_id"],
                "params": dict(spec["params"]),
                "material_id": spec["material_id"],
                "transform": {
                    "translation_mm": list(spec["translation_mm"]),
                    "rotation_deg": list(spec["rotation_deg"]),
                },
                "step_file": fname,
                "step_bytes": len(data),
                "step_sha256": _sha256(data),
                "measured_bbox_mm": tpl["bbox_mm"],
                "measured_volume_mm3": tpl["volume_mm3"],
                "solid_count": tpl["solid_count"],
                "is_valid": tpl["is_valid"],
                "analytic_bbox_max_error_mm": tpl["bbox_max_error_mm"],
                "analytic_volume_rel_error": tpl["volume_rel_error"],
            }
        )

    assembly_parts: list[dict[str, Any]] = [
        {
            "part_id": spec["part_id"],
            "name": spec["name"],
            "part_number": spec["part_number"],
            "step_path": str(step_paths[spec["part_id"]]),
            "material_id": spec["material_id"],
            "spec_notes": spec["spec_notes"],
            "quantity": 1,
            "transform": {
                "translation": list(spec["translation_mm"]),
                "rotation_deg": list(spec["rotation_deg"]),
            },
        }
        for spec in PART_SPECS
    ]

    # ---- 阶段 1：真实干涉检查（既有 ais.assembly.interference） -----------
    interference_report = check_interference(assembly_parts)
    inter_summary = interference_report["summary"]

    # ---- 阶段 2：真实 BOM（既有 ais.assembly.bom） -------------------------
    bom_report = build_bom(assembly_parts)
    bom_csv_text = bom_to_csv(bom_report)
    bom_json_text = bom_to_json(bom_report)
    (out / "bom.csv").write_bytes(bom_csv_text.encode("utf-8"))
    (out / "bom.json").write_text(bom_json_text, encoding="utf-8")
    artifacts.append({"kind": "bom_csv", "filename": "bom.csv", "bytes": len(bom_csv_text.encode("utf-8"))})
    artifacts.append({"kind": "bom_json", "filename": "bom.json", "bytes": len(bom_json_text.encode("utf-8"))})

    # ---- 阶段 3：公差尺寸链栈分析（新增 ais.assembly.tolerance） ----------
    tolerance_stacks = demo_tolerance_stacks()
    actual_clearance_check: dict[str, Any] = {}
    for chain_id, stack in tolerance_stacks.items():
        actual = stack["built_geometry_actual_clearance_mm"]
        actual_clearance_check[chain_id] = {
            "actual_diametral_clearance_mm": actual,
            "wc_min_mm": stack["wc_min_mm"],
            "wc_max_mm": stack["wc_max_mm"],
            "rss_min_mm": stack["rss_min_mm"],
            "rss_max_mm": stack["rss_max_mm"],
            "within_wc_band": _within(actual, stack["wc_min_mm"], stack["wc_max_mm"]),
            "within_rss_band": _within(actual, stack["rss_min_mm"], stack["rss_max_mm"]),
            "target_min_mm": stack["target_check"]["target_min_mm"],
            "target_max_mm": stack["target_check"]["target_max_mm"],
            "within_target": _within(
                actual, stack["target_check"]["target_min_mm"], stack["target_check"]["target_max_mm"]
            ),
        }

    # ---- 阶段 5 前置：真实 STEP → GLB 字节（供阶段 4 打包内嵌 + 阶段 5 汇报）--
    glb_bytes: dict[str, bytes] = {}
    glb_exports: list[dict[str, Any]] = []
    for spec in PART_SPECS:
        pid = spec["part_id"]
        res = export_glb_from_step(step_paths[pid], material=spec["glb_material"], name=pid)
        raw = res.glb
        glb_bytes[pid] = raw
        magic, version, declared = struct.unpack("<4sII", raw[:12])
        magic_ok = magic == b"glTF" and version == GLB_VERSION and declared == len(raw)
        fname = f"{pid}.glb"
        (out / fname).write_bytes(raw)
        artifacts.append({"kind": "glb", "part_id": pid, "filename": fname, "bytes": len(raw), "sha256": _sha256(raw)})
        glb_exports.append(
            {
                "part_id": pid,
                "filename": fname,
                "material": spec["glb_material"],
                "bytes": len(raw),
                "sha256": _sha256(raw),
                "magic": magic.decode("ascii", errors="replace"),
                "version": int(version),
                "declared_length": int(declared),
                "length_matches": declared == len(raw),
                "magic_ok": bool(magic_ok),
                "vertices": res.metadata["mesh"]["vertices"],
                "triangles": res.metadata["mesh"]["triangles"],
                "bbox_source_mm": res.metadata["bbox_source_mm"],
                "unit_scale": res.metadata["units"]["unit_scale"],
            }
        )

    # ---- 阶段 4：爆炸图轨迹 + 确定性 Blender 导出包（既有 ais.render） ------
    scene_assets: list[SceneAsset] = []
    for spec in PART_SPECS:
        tr = spec["translation_mm"]
        scene_assets.append(
            SceneAsset(
                asset_id=spec["part_id"],
                source_file=f"{spec['part_id']}.glb",
                material=spec["glb_material"],
                position=tuple(float(x) * SCENE_MM_TO_M for x in tr),
                rotation_deg=tuple(float(x) for x in spec["rotation_deg"]),
            )
        )
    scene = make_studio_scene(
        assets=scene_assets,
        scene_id="b7_three_part_assembly",
        unit="m",
        up_axis="Z",
        engine="CYCLES",
        resolution_x=1280,
        resolution_y=720,
        fps=24,
        frame_start=EXPLODE_START_FRAME,
        frame_end=EXPLODE_END_FRAME,
        samples=64,
        output_format="PNG",
        output_basename="b7_assembly_render",
    )
    tracks = exploded_view_animation(
        EXPLODE_SPECS,
        start_frame=EXPLODE_START_FRAME,
        end_frame=EXPLODE_END_FRAME,
        ease="ease_in_out",
        scene=scene,
    )
    validate_tracks(tracks, scene)

    track_rows: list[dict[str, Any]] = []
    all_displacements_exact = True
    for spec, track in zip(EXPLODE_SPECS, tracks):
        base = scene.asset_by_id(spec["asset_id"])
        assert base is not None
        direction = spec["direction"]
        dist = float(spec["distance"])
        dlen = math.sqrt(sum(c * c for c in direction))
        expected = tuple(base.position[i] + direction[i] / dlen * dist for i in range(3))
        p_start = evaluate_track(track, EXPLODE_START_FRAME)
        p_end = evaluate_track(track, EXPLODE_END_FRAME)
        err = max(abs(p_end.position[i] - expected[i]) for i in range(3))
        exact = err <= 1e-12
        all_displacements_exact = all_displacements_exact and exact
        track_rows.append(
            {
                "asset_id": spec["asset_id"],
                "track_id": track.track_id,
                "keyframe_count": len(track.keyframes),
                "direction": list(direction),
                "distance_m": dist,
                "start_position_m": [float(x) for x in p_start.position],
                "end_position_m": [float(x) for x in p_end.position],
                "expected_end_position_m": [float(x) for x in expected],
                "max_position_error_m": float(err),
                "displacement_exact": bool(exact),
            }
        )

    asset_files = [(f"{spec['part_id']}.glb", glb_bytes[spec["part_id"]]) for spec in PART_SPECS]
    bundle_1 = export_blender_bundle_bytes(scene, tracks, asset_files=asset_files, mode="render")
    bundle_2 = export_blender_bundle_bytes(scene, tracks, asset_files=asset_files, mode="render")
    bundle_deterministic = bundle_1 == bundle_2
    bundle_name = "b7_assembly_blender_bundle.zip"
    (out / bundle_name).write_bytes(bundle_1)
    artifacts.append(
        {"kind": "blender_bundle", "filename": bundle_name, "bytes": len(bundle_1), "sha256": _sha256(bundle_1)}
    )

    with zipfile.ZipFile(io.BytesIO(bundle_1)) as zf:
        bundle_entries = sorted(zf.namelist())
        manifest = json.loads(zf.read(ZIP_MANIFEST_NAME).decode("utf-8"))
        script_text = zf.read(ZIP_SCRIPT_NAME).decode("utf-8")
        readme_text = zf.read(ZIP_README_NAME).decode("utf-8")
    try:
        ast.parse(script_text)
        script_ast_ok = True
    except SyntaxError:  # pragma: no cover - 生成器保证合法；若坏则如实记录 False
        script_ast_ok = False
    expected_bundle_entries = sorted(
        [ZIP_MANIFEST_NAME, ZIP_SCRIPT_NAME, ZIP_README_NAME]
        + [ZIP_ASSETS_PREFIX + spec["part_id"] + ".glb" for spec in PART_SPECS]
    )

    bundle_info = {
        "filename": bundle_name,
        "bytes": len(bundle_1),
        "sha256": _sha256(bundle_1),
        "deterministic_rebuild_identical": bool(bundle_deterministic),
        "manifest_version": manifest.get("manifest_version"),
        "generator": manifest.get("generator"),
        "mode": manifest.get("mode"),
        "dry_run": manifest.get("dry_run"),
        "executed": manifest.get("executed"),
        "has_rendered_output": manifest.get("has_rendered_output"),
        "honesty_note": manifest.get("honesty_note"),
        "entries": bundle_entries,
        "entries_match_expected": bundle_entries == expected_bundle_entries,
        "embedded_assets": [
            {"source_file": a["source_file"], "embedded": a.get("embedded"), "bytes": a.get("bytes"), "sha256": a.get("sha256")}
            for a in manifest.get("assets", [])
        ],
        "animation_track_count": len(manifest.get("animation_tracks", [])),
        "script_ast_parse_ok": bool(script_ast_ok),
        "script_bytes": len(script_text.encode("utf-8")),
        "readme_has_blender_command": "blender --background --python render_scene.py" in readme_text,
        "checksums": manifest.get("checksums"),
    }

    exploded_view = {
        "scene": {
            "scene_id": scene.scene_id,
            "unit": scene.unit,
            "up_axis": scene.up_axis,
            "engine": scene.render.engine,
            "resolution": [scene.render.resolution_x, scene.render.resolution_y],
            "fps": scene.render.fps,
            "frame_start": scene.render.frame_start,
            "frame_end": scene.render.frame_end,
            "samples": scene.render.samples,
            "output_format": scene.render.output_format,
            "assets": [
                {
                    "asset_id": a.asset_id,
                    "source_file": a.source_file,
                    "material": a.material,
                    "position_m": [float(x) for x in a.position],
                    "rotation_deg": [float(x) for x in a.rotation_deg],
                }
                for a in scene.assets
            ],
        },
        "frame_range": [EXPLODE_START_FRAME, EXPLODE_END_FRAME],
        "track_count": len(tracks),
        "tracks": track_rows,
        "all_displacements_exact": bool(all_displacements_exact),
        "sampled_summary": summarize_tracks(tracks, max_samples=3),
        "bundle": bundle_info,
    }

    glb_stage = {
        "exports": glb_exports,
        "all_magic_ok": all(e["magic_ok"] for e in glb_exports),
        "count": len(glb_exports),
        "total_bytes": sum(e["bytes"] for e in glb_exports),
    }

    # ---- 汇总检查（逐项来自真实结果，绝不伪造） ----------------------------
    pair_clearances = {
        f"{pr['part_a']}__{pr['part_b']}": {
            "status": pr["status"],
            "min_clearance_mm": pr.get("min_clearance_mm"),
            "overlap_volume_mm3": pr.get("overlap_volume_mm3"),
            "narrow_phase_executed": pr.get("narrow_phase_executed"),
        }
        for pr in interference_report["pairs"]
    }
    tolerance_judgement = {
        chain_id: {
            "wc_pass": stack["wc_pass"],
            "rss_pass": stack["rss_pass"],
            "actual_within_rss": actual_clearance_check[chain_id]["within_rss_band"],
            "actual_within_wc": actual_clearance_check[chain_id]["within_wc_band"],
            "target_min_mm": stack["target_check"]["target_min_mm"],
            "target_max_mm": stack["target_check"]["target_max_mm"],
        }
        for chain_id, stack in tolerance_stacks.items()
    }
    pipeline_checks: dict[str, Any] = {
        "step_exports_ok": all(r["step_bytes"] > 0 and r["step_sha256"] for r in part_rows),
        "interference_passed": bool(inter_summary["passed"]),
        "interference_result": inter_summary["result"],
        "interference_count": inter_summary["interference_count"],
        "contact_count": inter_summary["contact_count"],
        "clear_count": inter_summary["clear_count"],
        "unavailable_count": inter_summary["unavailable_count"],
        "narrow_phase_executed_count": inter_summary["narrow_phase_executed_count"],
        "pair_clearances": pair_clearances,
        "bom_status": bom_report["status"],
        "bom_incomplete_items_count": bom_report["incomplete_items_count"],
        "bom_total_mass_known_g": bom_report["total_mass_known_g"],
        "bom_total_quantity": bom_report["total_quantity"],
        "tolerance_judgement": tolerance_judgement,
        "tolerance_rss_pass_all": all(s["rss_pass"] for s in tolerance_stacks.values()),
        "tolerance_actual_within_rss_all": all(v["within_rss_band"] for v in actual_clearance_check.values()),
        "tolerance_actual_within_wc_all": all(v["within_wc_band"] for v in actual_clearance_check.values()),
        "exploded_displacements_exact": bool(all_displacements_exact),
        "blender_bundle_dry_run": bool(
            manifest.get("dry_run") is True
            and manifest.get("executed") is False
            and manifest.get("has_rendered_output") is False
        ),
        "blender_bundle_deterministic": bool(bundle_deterministic),
        "blender_bundle_entries_match_expected": bool(bundle_info["entries_match_expected"]),
        "blender_bundle_script_ast_ok": bool(script_ast_ok),
        "glb_all_magic_ok": bool(glb_stage["all_magic_ok"]),
    }
    pipeline_checks["all_passed"] = bool(
        pipeline_checks["step_exports_ok"]
        and pipeline_checks["interference_passed"]
        and pipeline_checks["interference_count"] == 0
        and pipeline_checks["bom_status"] == "complete"
        and pipeline_checks["bom_incomplete_items_count"] == 0
        and pipeline_checks["tolerance_rss_pass_all"]
        and pipeline_checks["tolerance_actual_within_rss_all"]
        and pipeline_checks["exploded_displacements_exact"]
        and pipeline_checks["blender_bundle_dry_run"]
        and pipeline_checks["blender_bundle_deterministic"]
        and pipeline_checks["blender_bundle_entries_match_expected"]
        and pipeline_checks["blender_bundle_script_ast_ok"]
        and pipeline_checks["glb_all_magic_ok"]
    )

    result: dict[str, Any] = {
        "ok": True,
        "schema_version": DEMO_SCHEMA_VERSION,
        "module": DEMO_MODULE,
        "title": DEMO_TITLE,
        "disclaimer": DEMO_DISCLAIMER,
        "output_dir": str(out),
        "artifact_filenames": [a["filename"] for a in artifacts],
        "artifacts": artifacts,
        "part_count": len(part_rows),
        "parts": part_rows,
        "interference": interference_report,
        "bom": bom_report,
        "tolerance_stacks": tolerance_stacks,
        "actual_clearance_check": actual_clearance_check,
        "exploded_view": exploded_view,
        "glb": glb_stage,
        "pipeline_checks": pipeline_checks,
        "honesty_note": (
            "本报告全部数值来自真实 build123d/OCCT 几何、真实 STEP/GLB 字节与纯数学公差公式；"
            "Blender 工程包为 dry-run（executed=false，无渲染结果文件）；Blender 未在本机执行。"
        ),
    }

    report_text = json.dumps(result, ensure_ascii=False, indent=2)
    (out / "report.json").write_text(report_text, encoding="utf-8")
    return result


def cli_summary(result: Mapping[str, Any]) -> dict[str, Any]:
    """CLI 打印用紧凑摘要（完整报告见输出目录 report.json）。"""
    checks = result["pipeline_checks"]
    tol = {
        cid: {
            "nominal_gap_mm": _round(stack["nominal_gap_mm"]),
            "wc_min_mm": _round(stack["wc_min_mm"]),
            "wc_max_mm": _round(stack["wc_max_mm"]),
            "rss_min_mm": _round(stack["rss_min_mm"]),
            "rss_max_mm": _round(stack["rss_max_mm"]),
            "wc_pass": stack["wc_pass"],
            "rss_pass": stack["rss_pass"],
            "estimated_out_of_spec_ppm": _round(stack["estimated_out_of_spec_ppm"], 2),
            "actual_clearance_mm": stack["built_geometry_actual_clearance_mm"],
        }
        for cid, stack in result["tolerance_stacks"].items()
    }
    return {
        "ok": result["ok"],
        "module": result["module"],
        "output_dir": result["output_dir"],
        "artifact_filenames": result["artifact_filenames"],
        "interference": {
            "result": checks["interference_result"],
            "counts": {
                "interference": checks["interference_count"],
                "contact": checks["contact_count"],
                "clear": checks["clear_count"],
                "unavailable": checks["unavailable_count"],
            },
            "pair_clearances": checks["pair_clearances"],
        },
        "bom": {
            "status": checks["bom_status"],
            "total_quantity": checks["bom_total_quantity"],
            "total_mass_known_g": checks["bom_total_mass_known_g"],
        },
        "tolerance_stacks": tol,
        "tolerance_actual_within_rss_all": checks["tolerance_actual_within_rss_all"],
        "exploded_view": {
            "track_count": result["exploded_view"]["track_count"],
            "all_displacements_exact": checks["exploded_displacements_exact"],
            "bundle_bytes": result["exploded_view"]["bundle"]["bytes"],
            "bundle_dry_run": checks["blender_bundle_dry_run"],
            "bundle_deterministic": checks["blender_bundle_deterministic"],
            "bundle_sha256": result["exploded_view"]["bundle"]["sha256"],
        },
        "glb": {
            "count": result["glb"]["count"],
            "total_bytes": result["glb"]["total_bytes"],
            "all_magic_ok": checks["glb_all_magic_ok"],
        },
        "all_passed": checks["all_passed"],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ais.assembly.demo_pipeline",
        description="B 第七棒：轴承座 + 带法兰衬套 + 阶梯轴 3 件装配体端到端串联（干涉/BOM/公差栈/爆炸图+Blender包/GLB）",
    )
    parser.add_argument("--output-dir", default=None, help="产物输出目录（默认新建临时目录）")
    parser.add_argument("--quiet", action="store_true", help="不打印 JSON 摘要")
    args = parser.parse_args(argv)
    result = run_demo_pipeline(args.output_dir)
    if not args.quiet:
        print(json.dumps(cli_summary(result), ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


__all__ = [
    "BUSHING_PARAMS",
    "DEMO_DISCLAIMER",
    "DEMO_MODULE",
    "DEMO_SCHEMA_VERSION",
    "DEMO_TITLE",
    "EXPLODE_SPECS",
    "HOUSING_PARAMS",
    "PART_SPECS",
    "SHAFT_PARAMS",
    "cli_summary",
    "demo_tolerance_stacks",
    "main",
    "run_demo_pipeline",
]

if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
