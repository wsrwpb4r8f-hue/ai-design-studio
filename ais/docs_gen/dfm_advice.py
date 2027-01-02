"""D4-5 加工建议 Markdown + JSON（Machining & DFM Advice）。

结合材料、工艺（FDM 3D 打印 / CNC 铣削 / 钣金）与真实几何特征（壁厚、孔径、深径比、
圆角、配合…），联动既有 ``ais/engineering/knowledge_base.check_metrics`` 机检，生成
可执行的加工/打印建议：装夹与摆放方向、刀具/喷嘴与层高参考、关键风险与改进建议、
检验要点。

诚实边界：所有阈值/参数区间均为**离线工程经验参考值**，每条建议明确标注
「离线经验参考值，实际以车间工艺卡/试件为准」；缺输入规则记 ``missing_input``
（不计通过、不编造数值）。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

from ais.docs_gen.common import (
    GENERATOR,
    SCHEMA_VERSION,
    derive_kb_metrics,
    resolve_date,
)
from ais.docs_gen.errors import DocsGenError

MODULE = "docs_gen_dfm_advice"

DFM_PROCESSES: tuple[str, ...] = ("fdm_3d_print", "cnc_milling", "sheet_metal")
PROCESS_LABELS: dict[str, str] = {
    "fdm_3d_print": "FDM 3D 打印",
    "cnc_milling": "CNC 铣削",
    "sheet_metal": "钣金",
}
DFM_DISCLAIMER = (
    "离线经验参考值，实际以车间工艺卡/试件为准。本建议依据公开制造指南与通用车间经验的离线整理，"
    "不构成标准条文或设计许用值；未联网逐条复核，具体以设备能力、材料批号与正式工艺文件为准。"
)
REFERENCE_NOTE = "离线经验参考值，实际以车间工艺卡/试件为准"

# Named optional metric inputs accepted at the API / function boundary
_OPTIONAL_METRIC_NAMES: tuple[str, ...] = (
    "wall_thickness_mm",
    "hole_diameter_mm",
    "hole_depth_mm",
    "internal_corner_radius_mm",
    "hole_center_to_edge_mm",
    "overhang_angle_deg",
    "bridge_span_mm",
    "horizontal_hole_diameter_mm",
    "snap_fit_clearance_mm",
    "layer_height_mm",
    "first_layer_chamfer_mm",
    "smallest_pin_diameter_mm",
    "perimeter_count",
    "edge_chamfer_mm",
    "thread_depth_mm",
    "thread_nominal_d_mm",
    "pocket_depth_mm",
    "pocket_min_width_mm",
    "bend_radius_mm",
    "sheet_thickness_mm",
    "hole_to_bend_distance_mm",
    "flange_height_mm",
    "flange_width_mm",
    "printed_clearance_per_side_mm",
    "fastener_nominal_d_mm",
    "clearance_hole_d_mm",
)


def _cell(v: Any) -> str:
    s = "" if v is None else str(v)
    return s.replace("|", "\\|").replace("\n", " ").strip()


def _fmt(v: Any, nd: int = 2) -> str:
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "是" if v else "否"
    if isinstance(v, (int, float)):
        f = float(v)
        if f == 0:
            return "0"
        s = f"{f:.{nd}f}".rstrip("0").rstrip(".")
        return s if s not in ("-0", "") else "0"
    return str(v)


def _metric_summary_from_geometry(geom: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(geom, Mapping) or geom.get("status") != "ok":
        return {"status": "unavailable", "message": (geom or {}).get("message") if isinstance(geom, Mapping) else None}
    holes = geom.get("holes") if isinstance(geom.get("holes"), list) else []
    diams = [
        float(h["diameter"])
        for h in holes
        if isinstance(h, Mapping) and isinstance(h.get("diameter"), (int, float)) and not isinstance(h.get("diameter"), bool)
    ]
    lens: list[float] = []
    for h in holes:
        if not isinstance(h, Mapping):
            continue
        ln = h.get("length")
        if not (isinstance(ln, (int, float)) and not isinstance(ln, bool)):
            span = h.get("span")
            if isinstance(span, (list, tuple)) and len(span) == 2 and all(isinstance(x, (int, float)) for x in span):
                ln = abs(float(span[1]) - float(span[0]))
        if isinstance(ln, (int, float)) and not isinstance(ln, bool) and float(ln) > 0:
            lens.append(float(ln))
    radii = [
        float(r)
        for r in (geom.get("fillet_radii") or [])
        if isinstance(r, (int, float)) and not isinstance(r, bool) and float(r) > 0
    ] if isinstance(geom.get("fillet_radii"), list) else []
    return {
        "status": "ok",
        "source": geom.get("source"),
        "bbox_size_mm": geom.get("bbox_size_mm"),
        "volume_mm3": geom.get("volume_mm3"),
        "surface_area_mm2": geom.get("surface_area_mm2"),
        "hole_count": len(holes),
        "min_hole_diameter_mm": round(min(diams), 4) if diams else None,
        "max_hole_depth_mm": round(max(lens), 4) if lens else None,
        "max_hole_ld_ratio": round(max(lens) / min(diams), 4) if (diams and lens) else None,
        "fillet_count": len(radii),
        "min_fillet_radius_mm": round(min(radii), 4) if radii else None,
        "solid_count": geom.get("solid_count"),
        "watertight": geom.get("watertight"),
    }


def generate_dfm_advice(
    *,
    process: str,
    material_id: str,
    part_name: str | None = None,
    part_spec: Mapping[str, Any] | None = None,
    step_path: str | None = None,
    stl_path: str | None = None,
    measurement: Mapping[str, Any] | None = None,
    extra_metrics: Mapping[str, Any] | None = None,
    date: str | None = None,
    **metric_kwargs: Any,
) -> dict[str, Any]:
    """Generate machining / DFM advice as Markdown + JSON from real geometry, material and KB checks."""
    if not isinstance(process, str) or process not in DFM_PROCESSES:
        raise DocsGenError(
            "INVALID_PROCESS",
            f"process must be one of {list(DFM_PROCESSES)}, got {process!r}",
            field="process",
            allowed=list(DFM_PROCESSES),
        )
    if not isinstance(material_id, str) or not material_id.strip():
        raise DocsGenError("UNKNOWN_MATERIAL", "material_id is required", field="material_id")
    material_id = material_id.strip()
    from ais.engineering.materials import get_material

    material = get_material(material_id)
    if material is None:
        raise DocsGenError(
            "UNKNOWN_MATERIAL",
            f"unknown material_id {material_id!r}",
            field="material_id",
        )
    date_s = resolve_date(date)
    if part_spec is not None and not isinstance(part_spec, Mapping):
        raise DocsGenError("INVALID_PART_SPEC", "part_spec must be an object (PartSpec dict) or null")
    if measurement is not None and not isinstance(measurement, Mapping):
        raise DocsGenError("INVALID_MEASUREMENT", "measurement must be an object or null")
    if extra_metrics is not None and not isinstance(extra_metrics, Mapping):
        raise DocsGenError("INVALID_METRIC", "extra_metrics must be an object mapping metric names to numbers")

    unexpected = sorted(k for k in metric_kwargs if k not in _OPTIONAL_METRIC_NAMES)
    if unexpected:
        raise DocsGenError(
            "INVALID_METRIC",
            f"unknown metric parameter(s): {', '.join(unexpected)}; allowed: {list(_OPTIONAL_METRIC_NAMES)}",
        )
    overrides: dict[str, Any] = {}
    for k in _OPTIONAL_METRIC_NAMES:
        v = metric_kwargs.get(k)
        if v is not None:
            overrides[k] = v
    if isinstance(extra_metrics, Mapping):
        for k, v in extra_metrics.items():
            if v is not None:
                overrides[str(k)] = v

    has_spec = isinstance(part_spec, Mapping) and bool(part_spec)
    has_geometry = bool(step_path or stl_path or measurement)
    if not (has_spec or has_geometry or overrides):
        raise DocsGenError(
            "EMPTY_INPUT",
            "加工建议至少需要 part_spec / step_path / stl_path / measurement / 显式特征指标 之一",
        )

    from ais.engineering.advisor import analyze
    from ais.engineering.errors import EngineeringInputError

    advisor_res: dict[str, Any] | None = None
    warnings: list[str] = []
    if has_spec or has_geometry:
        analyze_process = process if process in ("fdm_3d_print", "cnc_milling") else "auto"
        try:
            advisor_res = analyze(
                measurement=measurement,
                material_id=material_id,
                process=analyze_process,
                part_spec=part_spec,
                step_path=step_path,
                stl_path=stl_path,
            )
        except EngineeringInputError as exc:
            raise DocsGenError(exc.code, exc.message) from None
        except ValueError as exc:
            msg = str(exc)
            if "unknown material_id" in msg:
                raise DocsGenError("UNKNOWN_MATERIAL", msg) from None
            if "invalid process" in msg:
                raise DocsGenError("INVALID_PROCESS", msg) from None
            if "does not exist" in msg:
                import pathlib as _pl

                _gname = _pl.Path(str(step_path or stl_path or "")).name or "geometry file"
                raise DocsGenError("GEOMETRY_NOT_FOUND", f"geometry file does not exist: {_gname}") from None
            raise DocsGenError("INVALID_INPUT", msg) from None

    geom = advisor_res["geometry"] if advisor_res is not None else None
    items = advisor_res["items"] if advisor_res is not None else {}
    geom_summary = _metric_summary_from_geometry(geom)

    metrics, metric_sources = derive_kb_metrics(part_spec=part_spec, geometry=geom, overrides=overrides)

    from ais.engineering.knowledge_base import KB_DISCLAIMER, check_metrics

    kb_report: dict[str, Any] | None = None
    kb_cats = [process, "assembly_fit"]
    if metrics:
        try:
            kb_report = check_metrics(metrics, categories=kb_cats)
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"知识库机检失败：{type(exc).__name__}")
    else:
        warnings.append("未提供可机检指标（缺几何实测、声明参数或显式特征值），知识库检查未执行。")

    kb_summary: dict[str, Any] | None = None
    hits: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    if kb_report is not None:
        s = kb_report["summary"]
        kb_summary = {
            "considered": s["considered"],
            "pass": s["pass"],
            "triggered": s["triggered"],
            "hits_by_severity": dict(s["hits_by_severity"]),
            "missing_input": s["missing_input"],
            "not_applicable": s["not_applicable"],
            "invalid_input": s["invalid_input"],
            "hit_rule_ids": list(s["hit_rule_ids"]),
        }
        hits = list(kb_report.get("hits") or [])
        missing = [r for r in (kb_report.get("results") or []) if r.get("state") == "missing_input"]

    bbox = geom_summary.get("bbox_size_mm") if geom_summary.get("status") == "ok" else None
    bbox3 = [float(x) for x in bbox] if isinstance(bbox, (list, tuple)) and len(bbox) == 3 else None
    m = metrics

    # ---- advice lists --------------------------------------------------------
    setup: list[str] = []
    tooling: list[str] = []
    improvements: list[str] = []
    inspection: list[str] = []

    if process == "fdm_3d_print":
        if bbox3:
            min_idx = min(range(3), key=lambda i: bbox3[i])
            axis_name = "XYZ"[min_idx]
            setup.append(
                f"摆放方向：实测包围盒 X×Y×Z = {_fmt(bbox3[0])} × {_fmt(bbox3[1])} × {_fmt(bbox3[2])} mm；"
                f"建议以最短边（{axis_name} = {_fmt(bbox3[min_idx])} mm）作为打印高度 Z，使最大平整面贴合打印平台，减少支撑与悬垂。"
            )
            fits = all(bbox3[i] <= lim + 1e-9 for i, lim in enumerate((220.0, 220.0, 250.0)))
            setup.append(
                f"成型空间：常见桌面机参考 220×220×250 mm —— "
                + ("零件可放入。" if fits else "⚠ 超出常见桌面机参考成型空间，需分件打印或大尺寸机型（见知识库规则 fdm_build_volume_fit）。")
            )
        ov_item = items.get("fdm_overhang_support") if isinstance(items, Mapping) else None
        if isinstance(ov_item, Mapping):
            setup.append(f"悬垂/支撑：{ov_item.get('message')}")
        else:
            setup.append("悬垂/支撑：未提供 STL 网格或未执行悬垂分析 —— 悬垂角未实测（需 STL 网格面法向分析）。")
        tooling.extend(
            [
                "喷嘴：0.4 mm 参考；层高 0.12–0.28 mm（约 0.3–0.7 × 喷嘴直径，参考知识库 fdm_layer_height）。",
                "壁圈数 ≥ 3（约 1.2 mm = 3 × 0.4 mm 线宽）；填充 15–25%（承力件按载荷提高），首层倒角/象脚补偿 0.2–0.4 mm。",
                "水平孔补偿：Ø < 3 mm 孔更易缩孔/椭圆，建议 +0.2–0.4 mm 补偿或打印后钻/铰修整（参考 fdm_horizontal_hole_shrinkage）。",
                "悬垂角 > 45° 需支撑或改朝向；桥接跨度尽量 ≤ 30 mm（参考 fdm_bridge_span）；打印/热床温度按线材厂商数据表。",
            ]
        )
        inspection.append("首件 FDM 检查：首层附着、象脚、悬垂/支撑面质量、水平孔径收缩、层间结合与外观。")

    elif process == "cnc_milling":
        for item_id, label in (
            ("cnc_envelope", "装夹与行程"),
            ("cnc_multi_setup", "装夹次数"),
            ("cnc_internal_corner_fillet", "内角圆角"),
            ("cnc_deep_hole_ratio", "深孔"),
        ):
            it = items.get(item_id) if isinstance(items, Mapping) else None
            if isinstance(it, Mapping):
                setup.append(f"{label}（{item_id}）：{it.get('message')}")
        if bbox3:
            setup.append(
                f"毛坯与基准：实测包络 {_fmt(bbox3[0])} × {_fmt(bbox3[1])} × {_fmt(bbox3[2])} mm，"
                f"参考毛坯 = 包络每边 +5 mm 余量 → {_fmt(bbox3[0] + 10)} × {_fmt(bbox3[1] + 10)} × {_fmt(bbox3[2] + 10)} mm；"
                "先加工基准面/基准孔，再按特征方向装夹，尽量单次装夹完成。"
            )
        setup.append("薄壁/悬空处加辅助支撑或留工艺筋；翻面时保证基准统一、避免重复找正误差。")
        tooling.extend(
            [
                "刀具：立铣刀半径 ≤ 内角圆角半径（无圆角内腔按刀具半径 R3/R6 参考，参考 cnc_internal_corner_radius）；钻孔用标准麻花钻直径系列（参考 cnc_standard_drill_size）。",
                "深孔 L/D > 4 建议分次啄钻排屑；深腔深宽比按知识库 cnc_pocket_depth_to_width_ratio 参考；深孔/深腔注意冷却与排屑。",
                "去毛刺与倒角：未注倒角 C0.3–C0.5（参考 cnc_edge_chamfer_deburr）；锐边倒钝，螺纹有效旋合深度按知识库 cnc_thread_engagement_depth 参考。",
            ]
        )
        inspection.append("首件 CNC 检查：关键尺寸与孔位（卡尺/三坐标）、孔径与深径、去毛刺倒角、表面粗糙度按图。")

    else:  # sheet_metal
        if bbox3:
            setup.append(
                f"下料与折弯：实测包络 {_fmt(bbox3[0])} × {_fmt(bbox3[1])} × {_fmt(bbox3[2])} mm；"
                "按板厚选择折弯模（V 槽宽参考 ≈ 6–8 × 板厚），折弯方向尽量一致，避免交叉折弯与过短翻边。"
            )
        setup.append("装夹/定位：先冲孔/激光切割后折弯，使用靠栅/定位销保证孔位到折弯边距离；折弯前去除毛刺。")
        tooling.extend(
            [
                "折弯内半径：参考 ≥ 板厚（视材料延展性，硬铝/高强钢可能需更大；参考 sheet_min_bend_radius）。",
                "孔径 ≥ 板厚参考（参考 sheet_min_hole_diameter）；孔边到折弯线距离、翻边高度与最小折弯宽度按知识库 sheet_* 规则。",
                "展开 K 因子参考 0.33–0.44（依材料/工艺，需按折弯机实测修正，参考 sheet_k_factor_bend_allowance）；转角设工艺缺口/避让槽防撕裂。",
                "锐边倒钝去毛刺；焊接/铆接件注意热变形与变形校正顺序。",
            ]
        )
        inspection.append("首件钣金检查：折弯角度与展开尺寸、孔位/孔径、折弯边无裂纹/拉伤、翻边高度与去毛刺。")

    # geometry-derived inspection points (only from real measured data)
    if geom_summary.get("status") == "ok":
        if bbox3:
            inspection.append(f"外形尺寸 {_fmt(bbox3[0])} × {_fmt(bbox3[1])} × {_fmt(bbox3[2])} mm：卡尺/千分尺检验。")
        if geom_summary.get("hole_count"):
            inspection.append(
                f"孔特征 {geom_summary['hole_count']} 个，最小直径 Ø{_fmt(geom_summary.get('min_hole_diameter_mm'), 3)} mm：塞规/内径千分尺检验。"
            )
        if geom_summary.get("max_hole_ld_ratio") is not None:
            inspection.append(
                f"最大孔深径比 L/D = {_fmt(geom_summary.get('max_hole_ld_ratio'), 3)}（最大孔深 {_fmt(geom_summary.get('max_hole_depth_mm'), 3)} mm）：深度尺检验。"
            )
        if geom_summary.get("min_fillet_radius_mm") is not None:
            inspection.append(f"圆角最小 R{_fmt(geom_summary.get('min_fillet_radius_mm'), 3)} mm：半径规检验。")
    if "wall_thickness_mm" in m:
        inspection.append(f"壁厚 {_fmt(m['wall_thickness_mm'], 3)} mm：测厚仪/卡尺多点检验。")
    if isinstance(part_spec, Mapping) and isinstance(part_spec.get("parameters"), list):
        crit = [
            p
            for p in part_spec["parameters"]
            if isinstance(p, Mapping) and p.get("value") is not None and str(p.get("criticality") or "").lower() == "critical"
        ]
        if crit:
            names = "、".join(f"{p.get('name')}={_fmt(p.get('value'), 3)} {p.get('unit') or ''}".strip() for p in crit)
            inspection.append(f"图纸关键尺寸（PartSpec critical 参数）：{names} —— 逐项按图检验。")
    inspection.append("按正式图纸与车间工艺卡执行首件检验（FAI）并记录实测值；批量首件批准后再放行。")

    risks: list[dict[str, Any]] = []
    sev_lbl = {"critical": "严重 critical", "warn": "警告 warn", "info": "提示 info"}
    for h in hits:
        risks.append(
            {
                "source": "knowledge_base",
                "rule_id": h.get("rule_id"),
                "severity": h.get("severity"),
                "severity_label": sev_lbl.get(h.get("severity"), h.get("severity")),
                "title": h.get("title"),
                "message": h.get("message"),
                "observed": h.get("observed"),
                "threshold": h.get("threshold"),
                "recommended_range": h.get("recommended_range"),
                "source_note": h.get("source_note"),
            }
        )
        improvements.append(
            f"`{h.get('rule_id')}` {h.get('title')}（{sev_lbl.get(h.get('severity'), h.get('severity'))}）："
            f"{h.get('recommended_range')} —— {h.get('rationale')}"
        )
    # advisor process item warnings (only for requested process; avoid double counting KB rule ids)
    if process in ("fdm_3d_print", "cnc_milling") and isinstance(items, Mapping):
        for item_id, it in items.items():
            if item_id in ("cost_estimate", "fea_stress", "interference_check"):
                continue
            if isinstance(it, Mapping) and it.get("status") in ("warn", "critical"):
                msg = str(it.get("message") or "")
                if any(msg and msg in str(r.get("message")) for r in risks):
                    continue
                risks.append(
                    {
                        "source": "advisor",
                        "item_id": item_id,
                        "severity": it.get("status"),
                        "severity_label": sev_lbl.get(it.get("status"), it.get("status")),
                        "title": it.get("title"),
                        "message": msg,
                        "observed": it.get("value"),
                        "threshold": None,
                        "recommended_range": None,
                        "source_note": it.get("basis"),
                    }
                )
                improvements.append(f"`{item_id}` {it.get('title')}：{msg}")
    for r in missing:
        risks.append(
            {
                "source": "knowledge_base",
                "rule_id": r.get("rule_id"),
                "severity": "unchecked",
                "severity_label": "缺输入未检查",
                "title": r.get("title"),
                "message": f"缺输入指标 {r.get('threshold') or r.get('condition_summary') or ''} → 未检查（不计通过）",
                "observed": r.get("observed"),
                "threshold": r.get("threshold"),
                "recommended_range": r.get("recommended_range"),
                "source_note": r.get("source_note"),
            }
        )
    if not hits and not any(r["source"] == "advisor" for r in risks):
        improvements.append("知识库已机检规则未触发告警；仍建议按车间工艺卡首件检验并核对未覆盖特征（如表面处理、毛刺要求）。")
    if not improvements:
        improvements.append("无触发告警；按通用工艺规范与首件检验执行。")

    # ---- Markdown ------------------------------------------------------------
    raw_name = part_name
    if not raw_name and isinstance(part_spec, Mapping):
        raw_name = part_spec.get("title")
    part_name_s = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else "零件"
    ma = material.get("typical_processes") or []
    mat_match = process in ma

    md: list[str] = []
    md.append(f"# 加工建议（Machining & DFM Advice）— {part_name_s}")
    md.append("")
    md.append(f"> **{REFERENCE_NOTE}。**")
    md.append("")
    md.append(f"- 文档生成：{date_s} · 生成器 `{GENERATOR}`（模块 K / D4）")
    md.append(f"- 工艺：**{PROCESS_LABELS[process]}**（`{process}`） · 材料：**{material.get('name')}**（`{material_id}`）")
    md.append(
        f"- 材料库典型工艺：{'、'.join(PROCESS_LABELS.get(p, p) for p in ma) or '未标注'}"
        + ("" if mat_match else " —— ⚠ 所选工艺不在该材料库典型工艺中，请核对材料/工艺匹配性")
    )
    md.append("- 数据依据：真实几何实测 / PartSpec 声明参数 / 调用方显式特征值 + 工程规则知识库机检；本建议不替代车间工艺卡与试件验证。")
    md.append("")

    md.append("## 1. 输入特征与机检指标")
    md.append("")
    if geom_summary.get("status") == "ok":
        md.append(f"- 几何：`{geom_summary.get('source')}` 实测" + (f"，包围盒 {_fmt(bbox3[0])} × {_fmt(bbox3[1])} × {_fmt(bbox3[2])} mm" if bbox3 else ""))
        md.append(
            f"- 特征：孔 {geom_summary.get('hole_count')} 个（最小 Ø{_fmt(geom_summary.get('min_hole_diameter_mm'), 3)} mm，"
            f"最大深径比 {_fmt(geom_summary.get('max_hole_ld_ratio'), 3)}）；圆角 {geom_summary.get('fillet_count')} 处"
            f"（最小 R{_fmt(geom_summary.get('min_fillet_radius_mm'), 3)} mm）；体积 {_fmt(geom_summary.get('volume_mm3'), 2)} mm³。"
        )
    else:
        md.append("- 几何：未提供 STEP/STL/measurement，几何特征未实测。")
    if metrics:
        md.append("")
        md.append("| 指标 | 数值 | 来源 |")
        md.append("|---|---:|---|")
        for k, v in metrics.items():
            md.append(f"| `{_cell(k)}` | {_fmt(v, 3)} | {_cell(metric_sources.get(k, '—'))} |")
    else:
        md.append("- 未提供可机检指标。")
    md.append("")

    md.append("## 2. 装夹 / 摆放方向建议")
    md.append("")
    md.append(f"> {REFERENCE_NOTE}。")
    md.append("")
    for s in setup:
        md.append(f"- {s}")
    md.append("")

    md.append("## 3. 刀具 / 喷嘴与工艺参数参考")
    md.append("")
    md.append(f"> {REFERENCE_NOTE}。")
    md.append("")
    for s in tooling:
        md.append(f"- {s}")
    md.append("")

    md.append("## 4. 关键风险与改进建议")
    md.append("")
    if kb_summary is not None:
        md.append(
            f"知识库机检（类别：{', '.join(kb_cats)}）共 {kb_summary['considered']} 条：通过 {kb_summary['pass']} / "
            f"触发 {kb_summary['triggered']}（严重 {kb_summary['hits_by_severity'].get('critical', 0)} · "
            f"警告 {kb_summary['hits_by_severity'].get('warn', 0)} · 提示 {kb_summary['hits_by_severity'].get('info', 0)}）/ "
            f"缺输入 {kb_summary['missing_input']}。"
        )
        md.append("")
    triggered_hits = [r for r in risks if r["source"] == "knowledge_base" and r["severity"] != "unchecked"]
    advisor_hits = [r for r in risks if r["source"] == "advisor"]
    if triggered_hits or advisor_hits:
        md.append("| 严重度 | 来源 | 规则/项目 | 标题 | 实测 | 推荐/说明 |")
        md.append("|---|---|---|---|---|---|")
        for r in triggered_hits:
            md.append(
                f"| {r['severity_label']} | 知识库 | `{_cell(r['rule_id'])}` | {_cell(r['title'])} | "
                f"{_cell(r['observed'])} | {_cell(r.get('recommended_range') or r.get('threshold'))}；{_cell(r.get('message'))} |"
            )
        for r in advisor_hits:
            md.append(
                f"| {r['severity_label']} | 工程顾问 | `{_cell(r.get('item_id'))}` | {_cell(r['title'])} | "
                f"{_cell(r['observed'])} | {_cell(r['message'])} |"
            )
    else:
        md.append("- 已机检规则与顾问检查均未触发告警。")
    if missing:
        md.append("")
        md.append("**缺输入未检查（missing_input，不计通过）**：" + "、".join(f"`{r.get('rule_id')}`" for r in missing))
    md.append("")
    md.append("**改进建议**：")
    md.append("")
    for imp in improvements:
        md.append(f"- {imp}")
    md.append("")

    md.append("## 5. 检验要点")
    md.append("")
    md.append(f"> {REFERENCE_NOTE}。")
    md.append("")
    for c in inspection:
        md.append(f"- [ ] {c}")
    md.append("")

    md.append("## 6. 声明与局限性")
    md.append("")
    md.append(f"- {DFM_DISCLAIMER}")
    md.append(f"- 知识库声明：{KB_DISCLAIMER}")
    md.append("- 几何特征来自真实 STEP/STL/measurement 实测或 PartSpec 声明参数；缺输入规则诚实记 missing_input，不编造数值。")
    md.append("- 本建议不包含真实切片（slicer）模拟、CAM 刀路验证、夹具设计校核与试切数据；实际加工前请按车间工艺卡与试件确认。")
    md.append("- 本建议由离线确定性生成器自动生成。")
    md.append("")

    markdown = "\n".join(md)

    advice = {
        "setup_and_orientation": setup,
        "tooling_and_parameters": tooling,
        "risks": risks,
        "improvements": improvements,
        "inspection_points": inspection,
    }
    json_payload = {
        "schema_version": SCHEMA_VERSION,
        "module": MODULE,
        "generator": GENERATOR,
        "is_estimate": True,
        "disclaimer": DFM_DISCLAIMER,
        "reference_note": REFERENCE_NOTE,
        "date": date_s,
        "part_name": part_name_s,
        "process": process,
        "process_label": PROCESS_LABELS[process],
        "material": {
            "id": material.get("id"),
            "name": material.get("name"),
            "category": material.get("category"),
            "density_g_cm3": material.get("density_g_cm3"),
            "typical_processes": ma,
            "processes_note": material.get("processes_note"),
            "disclaimer": material.get("disclaimer"),
        },
        "geometry": geom_summary,
        "metrics": metrics,
        "metric_sources": metric_sources,
        "kb": {
            "categories": kb_cats,
            "summary": kb_summary,
            "disclaimer": KB_DISCLAIMER,
        },
        "advice": advice,
    }
    json_str = json.dumps(json_payload, ensure_ascii=False, indent=2, sort_keys=False)

    return {
        "ok": True,
        "module": MODULE,
        "generator": GENERATOR,
        "schema_version": SCHEMA_VERSION,
        "is_estimate": True,
        "disclaimer": DFM_DISCLAIMER,
        "reference_note": REFERENCE_NOTE,
        "date": date_s,
        "part_name": part_name_s,
        "process": process,
        "process_label": PROCESS_LABELS[process],
        "material_id": material_id,
        "material": json_payload["material"],
        "process_material_match": bool(mat_match),
        "geometry": geom_summary,
        "metrics": metrics,
        "metric_sources": metric_sources,
        "kb": {
            "categories": kb_cats,
            "summary": kb_summary,
            "hits": hits,
            "missing": [{"rule_id": r.get("rule_id"), "title": r.get("title")} for r in missing],
            "disclaimer": KB_DISCLAIMER,
        },
        "advice": advice,
        "markdown": markdown,
        "markdown_bytes": len(markdown.encode("utf-8")),
        "markdown_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "json": json_str,
        "json_sha256": hashlib.sha256(json_str.encode("utf-8")).hexdigest(),
        "warnings": warnings,
    }


def write_dfm_advice_files(markdown_path: str | Any, json_path: str | Any, result: dict[str, Any]) -> tuple[Any, Any]:
    from pathlib import Path

    mp = Path(markdown_path)
    jp = Path(json_path)
    mp.parent.mkdir(parents=True, exist_ok=True)
    jp.parent.mkdir(parents=True, exist_ok=True)
    mp.write_text(result["markdown"], encoding="utf-8")
    jp.write_text(result["json"], encoding="utf-8")
    return mp, jp


__all__ = [
    "DFM_DISCLAIMER",
    "DFM_PROCESSES",
    "MODULE",
    "PROCESS_LABELS",
    "REFERENCE_NOTE",
    "generate_dfm_advice",
    "write_dfm_advice_files",
]
