"""D4-4 设计说明书 Markdown（Design Report）：项目/零件名称、原始意图、核心尺寸/材料/工艺、
包围盒/体积/质量估算、工程规则知识库检查摘要（通过/警告/严重）、可选成本/应力参考
（诚实标明估算非报价 / 非 3D FEA）、变更与局限性声明。

真实数据来源：
  * ``ais.engineering.advisor.analyze`` —— 真实 STEP B-rep / STL 网格实测几何、质量估算、
    可选参数化成本参考估算（``include_estimates=true``，非报价）与一阶材料力学解析应力参考
    （``load_case``，非 3D 有限元）；
  * ``ais.engineering.knowledge_base.check_metrics`` —— 可机检工程规则摘要；
  * ``ais.engineering.materials`` —— 材料典型参考密度（带区间不确定度）。

空输入（既无 part_spec 又无几何/measurement）→ ``EMPTY_INPUT``；零件名为空 → ``INVALID_PART_NAME``。
"""

from __future__ import annotations

import hashlib
from typing import Any, Mapping, Sequence

from ais.docs_gen.common import (
    GENERATOR,
    SCHEMA_VERSION,
    derive_kb_metrics,
    kb_categories_for_process,
    resolve_date,
)
from ais.docs_gen.errors import DocsGenError

MODULE = "docs_gen_design_report"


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


def _normalize_revisions(revisions: Any) -> list[dict[str, str]]:
    if revisions is None:
        return []
    if isinstance(revisions, (str, bytes, Mapping)):
        raise DocsGenError("INVALID_REVISIONS", "revisions must be a list of strings or objects")
    if not isinstance(revisions, Sequence):
        raise DocsGenError("INVALID_REVISIONS", "revisions must be a list of strings or objects")
    out: list[dict[str, str]] = []
    for i, item in enumerate(revisions):
        if isinstance(item, str) and item.strip():
            out.append({"version": f"r{i + 1}", "date": "—", "author": "—", "description": item.strip()})
        elif isinstance(item, Mapping):
            out.append(
                {
                    "version": str(item.get("version") or f"r{i + 1}"),
                    "date": str(item.get("date") or "—"),
                    "author": str(item.get("author") or "—"),
                    "description": str(item.get("description") or item.get("note") or "").strip() or "—",
                }
            )
        else:
            raise DocsGenError("INVALID_REVISIONS", f"revisions[{i}] must be a non-empty string or object")
    return out


def generate_design_report(
    *,
    part_name: str,
    part_spec: Mapping[str, Any] | None = None,
    step_path: str | None = None,
    stl_path: str | None = None,
    measurement: Mapping[str, Any] | None = None,
    material_id: str | None = None,
    process: str = "auto",
    include_cost: bool = False,
    cost_quantity: int = 1,
    load_case: Mapping[str, Any] | None = None,
    design_intent: str | None = None,
    revisions: Sequence[Any] | None = None,
    drawing_number: str | None = None,
    date: str | None = None,
) -> dict[str, Any]:
    """Generate a structured Markdown design report (design specification) for a part."""
    if not isinstance(part_name, str) or not part_name.strip():
        raise DocsGenError("INVALID_PART_NAME", "part_name must be a non-empty string")
    part_name_s = part_name.strip()
    date_s = resolve_date(date)
    drawing_no = (drawing_number or "").strip() or None
    if part_spec is not None and not isinstance(part_spec, Mapping):
        raise DocsGenError("INVALID_PART_SPEC", "part_spec must be an object (PartSpec dict) or null")
    if measurement is not None and not isinstance(measurement, Mapping):
        raise DocsGenError("INVALID_MEASUREMENT", "measurement must be an object or null")
    if load_case is not None and not isinstance(load_case, Mapping):
        raise DocsGenError("INVALID_LOAD_CASE", "load_case must be an object or null")
    if not (isinstance(part_spec, Mapping) and part_spec) and not step_path and not stl_path and not measurement:
        raise DocsGenError(
            "EMPTY_INPUT",
            "设计说明书至少需要 part_spec / step_path / stl_path / measurement 之一",
        )
    revs = _normalize_revisions(revisions)

    from ais.engineering.advisor import analyze
    from ais.engineering.errors import EngineeringInputError
    from ais.engineering.knowledge_base import KB_DISCLAIMER, check_metrics, get_rule
    from ais.engineering.materials import get_material

    try:
        res = analyze(
            measurement=measurement,
            material_id=material_id,
            process=process or "auto",
            part_spec=part_spec,
            step_path=step_path,
            stl_path=stl_path,
            include_estimates=bool(include_cost),
            load_case=load_case,
            cost_quantity=cost_quantity,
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

    geom = res["geometry"]
    proc = res["process"]
    resolved_process = proc.get("resolved")
    items = res["items"]
    material = res.get("material")
    warn_list: list[str] = []

    if geom.get("status") != "ok":
        warn_list.append("未提供可用几何：包围盒 / 体积 / 质量 / 机检几何指标诚实 unavailable，不编造数值。")

    # ---- knowledge base check ------------------------------------------------
    kb_metrics, kb_sources = derive_kb_metrics(part_spec=part_spec, geometry=geom)
    kb_report: dict[str, Any] | None = None
    kb_cats = kb_categories_for_process(resolved_process)
    if kb_metrics:
        try:
            kb_report = check_metrics(kb_metrics, categories=kb_cats)
        except Exception as exc:  # noqa: BLE001 - 机检失败要诚实记录而不是伪造通过
            warn_list.append(f"知识库机检失败：{type(exc).__name__}")
            kb_report = None
    kb_summary = None
    if kb_report is not None:
        s = kb_report["summary"]
        sev = s["hits_by_severity"]
        kb_summary = {
            "executed": True,
            "categories": kb_cats if kb_cats is not None else list(kb_report["filters"]["categories"] or []),
            "considered": s["considered"],
            "pass": s["pass"],
            "triggered": s["triggered"],
            "critical": sev.get("critical", 0),
            "warn": sev.get("warn", 0),
            "info": sev.get("info", 0),
            "missing_input": s["missing_input"],
            "invalid_input": s["invalid_input"],
            "not_applicable": s["not_applicable"],
            "hit_rule_ids": list(s["hit_rule_ids"]),
            "missing_rule_ids": [r["rule_id"] for r in kb_report["results"] if r["state"] == "missing_input"],
        }

    # ---- cost & stress items -------------------------------------------------
    cost_item = items.get("cost_estimate") if include_cost else None
    cost_available = bool(
        include_cost and isinstance(cost_item, Mapping) and (cost_item.get("details") or {}).get("implemented")
        and cost_item.get("status") not in ("unavailable", None)
    )
    stress_item = items.get("fea_stress") if load_case is not None else None
    stress_available = bool(
        load_case is not None and isinstance(stress_item, Mapping) and stress_item.get("status") == "analytical_estimate"
    )

    # ---- Markdown ------------------------------------------------------------
    md: list[str] = []
    md.append(f"# 设计说明书（Design Report）— {part_name_s}")
    md.append("")
    md.append(f"- 文档生成：{date_s} · 生成器 `{GENERATOR}`（模块 K / D4）")
    md.append(f"- 图号：{drawing_no or '—'}")
    if material:
        md.append(f"- 材料：{material.get('name')}（`{material.get('id')}`，密度 {_fmt(material.get('density_g_cm3'), 3)} g/cm³ 典型参考值）")
    else:
        md.append(f"- 材料：{material_id or '未指定'}")
    md.append(f"- 工艺：{proc.get('resolved_label')}（请求={proc.get('requested')} → 解析={resolved_process}；{proc.get('basis')}）")
    md.append(f"- 估算数量：{cost_quantity}")
    md.append("")

    md.append("## 1. 原始意图与核心尺寸")
    md.append("")
    intent = (design_intent or "").strip()
    if not intent and isinstance(part_spec, Mapping):
        intent = str(part_spec.get("summary") or part_spec.get("title") or "").strip()
    md.append(f"**原始意图**：{intent or '未提供设计意图说明。'}")
    md.append("")
    if isinstance(part_spec, Mapping):
        title = part_spec.get("title")
        ptype = part_spec.get("part_type")
        if title or ptype:
            md.append(f"- 零件名称：{title or part_name_s} · 类型：{ptype or '—'}")
        params = part_spec.get("parameters")
        if isinstance(params, Sequence) and not isinstance(params, (str, bytes)) and params:
            md.append("")
            md.append("| 参数 | 数值 | 单位 | 说明 | 范围 | 来源 | 已确认 | 关键性 |")
            md.append("|---|---:|---|---|---|---|---|---|")
            for p in params:
                if not isinstance(p, Mapping):
                    continue
                rng = (
                    f"{_fmt(p.get('min'))} – {_fmt(p.get('max'))}" if (p.get("min") is not None or p.get("max") is not None) else "—"
                )
                md.append(
                    f"| {_cell(p.get('name'))} | {_fmt(p.get('value'), 3)} | {_cell(p.get('unit') or '')} | "
                    f"{_cell(p.get('description') or '')} | {rng} | {_cell(p.get('source') or '—')} | "
                    f"{'是' if p.get('confirmed') else '否'} | {_cell(p.get('criticality') or '—')} |"
                )
        else:
            md.append("- 未提供 PartSpec 参数表。")
        assumptions = part_spec.get("assumptions")
        if isinstance(assumptions, Sequence) and assumptions:
            md.append("")
            md.append("**建模假设**：")
            for a in assumptions:
                if isinstance(a, Mapping):
                    src = a.get("source")
                    md.append(f"- {a.get('id') or ''} {a.get('text') or ''}" + (f"（来源：{src}）" if src else ""))
                elif isinstance(a, str):
                    md.append(f"- {a}")
        oq = part_spec.get("open_questions")
        if isinstance(oq, Sequence) and oq:
            md.append("")
            md.append("**待澄清问题**：")
            for q in oq:
                md.append(f"- {q if isinstance(q, str) else _cell(q)}")
    else:
        md.append("- 未提供 PartSpec 参数表。")
    md.append("")

    md.append("## 2. 包围盒 / 体积 / 质量估算")
    md.append("")
    if geom.get("status") == "ok":
        bbox = geom.get("bbox_size_mm")
        bmin = geom.get("bbox_min_mm")
        bmax = geom.get("bbox_max_mm")
        md.append(f"- 几何来源：`{geom.get('source')}` 真实几何实测（build123d/OCCT B-rep 或 trimesh 网格）")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 3:
            md.append(f"- 包围盒尺寸：**{_fmt(bbox[0])} × {_fmt(bbox[1])} × {_fmt(bbox[2])} mm**（X × Y × Z）")
        if isinstance(bmin, (list, tuple)) and isinstance(bmax, (list, tuple)) and len(bmin) == 3 == len(bmax):
            md.append(
                f"- 包围盒范围：min ({_fmt(bmin[0])}, {_fmt(bmin[1])}, {_fmt(bmin[2])}) → "
                f"max ({_fmt(bmax[0])}, {_fmt(bmax[1])}, {_fmt(bmax[2])}) mm"
            )
        md.append(f"- 体积：**{_fmt(geom.get('volume_mm3'), 2)} mm³**（{_fmt(geom.get('volume_cm3'), 3)} cm³）")
        md.append(f"- 表面积：{_fmt(geom.get('surface_area_mm2'), 2)} mm²")
        com = geom.get("center_of_mass_mm")
        if isinstance(com, (list, tuple)) and len(com) == 3:
            md.append(f"- 质心：({_fmt(com[0], 3)}, {_fmt(com[1], 3)}, {_fmt(com[2], 3)}) mm（{geom.get('center_of_mass_basis') or '真实几何'}）")
        md.append(
            f"- 实体数：{geom.get('solid_count')} · 几何有效：{_fmt(geom.get('shape_valid'))} · 水密：{_fmt(geom.get('watertight'))}"
        )
        holes = geom.get("holes") if isinstance(geom.get("holes"), list) else []
        if holes:
            diams = [h.get("diameter") for h in holes if isinstance(h, Mapping) and isinstance(h.get("diameter"), (int, float))]
            md.append(f"- 识别孔特征：{len(holes)} 个" + (f"（最小 Ø{_fmt(min(diams))} mm）" if diams else ""))
        radii = geom.get("fillet_radii") if isinstance(geom.get("fillet_radii"), list) else []
        if radii:
            md.append(f"- 识别圆角特征：{len(radii)} 处（最小 R{_fmt(min(radii))} mm）")
    else:
        md.append(f"- 几何：**unavailable** —— {geom.get('message') or '未提供几何'}")
    md.append("")
    mass_item = items.get("mass_g")
    if isinstance(mass_item, Mapping) and mass_item.get("value") is not None:
        det = mass_item.get("details") or {}
        rng = det.get("range_g")
        md.append(
            f"- **质量估算（典型）**：{_fmt(mass_item.get('value'), 2)} g"
            + (f"，密度区间对应 {_fmt(rng[0], 2)}–{_fmt(rng[1], 2)} g" if isinstance(rng, list) and len(rng) == 2 else "")
            + f"（{mass_item.get('unit')}）。"
        )
        md.append(f"- 依据：{mass_item.get('basis')}")
        if mass_item.get("assumptions"):
            md.append("- 假设：" + "；".join(str(a) for a in mass_item["assumptions"]))
        if mass_item.get("uncertainty"):
            md.append(f"- 不确定性：{mass_item['uncertainty']}")
    elif isinstance(mass_item, Mapping):
        md.append(f"- 质量估算：**unavailable** —— {mass_item.get('message') or '缺体积或材料'}")
    else:
        md.append("- 质量估算：未计算（缺几何或材料）。")
    md.append("")

    md.append("## 3. 工程规则知识库检查摘要")
    md.append("")
    if kb_report is not None and kb_summary is not None:
        md.append(
            f"- 机检类别：{', '.join(kb_cats) if kb_cats else '全部（未限定工艺）'} · 可机检规则共 **{kb_summary['considered']}** 条："
            f"通过 **{kb_summary['pass']}** / 触发 **{kb_summary['triggered']}**"
            f"（严重 critical **{kb_summary['critical']}** · 警告 warn **{kb_summary['warn']}** · 提示 info **{kb_summary['info']}**）/ "
            f"缺输入 {kb_summary['missing_input']} / 输入非法 {kb_summary['invalid_input']} / 不适用 {kb_summary['not_applicable']}。"
        )
        hits = kb_report.get("hits") or []
        if hits:
            md.append("")
            md.append("| 严重度 | 规则 ID | 标题 | 实测 | 阈值/范围 | 说明 |")
            md.append("|---|---|---|---|---|---|")
            sev_lbl = {"critical": "严重 critical", "warn": "警告 warn", "info": "提示 info"}
            for h in hits:
                md.append(
                    f"| {sev_lbl.get(h.get('severity'), h.get('severity'))} | `{_cell(h.get('rule_id'))}` | "
                    f"{_cell(h.get('title'))} | {_cell(h.get('observed'))} | {_cell(h.get('threshold') or h.get('recommended_range'))} | "
                    f"{_cell(h.get('message'))} |"
                )
        else:
            md.append("- 已机检规则 **全部通过**（0 条触发）。")
        if kb_summary["missing_rule_ids"]:
            md.append("- 缺输入未判定（missing_input，不计通过）：" + "、".join(f"`{r}`" for r in kb_summary["missing_rule_ids"]))
        md.append("- 机检指标来源：" + "；".join(f"`{k}`←{v}" for k, v in sorted(kb_sources.items())))
        md.append(f"- 声明：{KB_DISCLAIMER}")
    else:
        md.append("- 未提供可机检指标（缺几何实测与声明参数），知识库检查**未执行**（不等于通过）。")
    md.append("")

    md.append("## 4. 成本 / 应力参考（诚实标注：估算，非报价 / 非 3D FEA）")
    md.append("")
    md.append("### 4.1 成本参考")
    if not include_cost:
        md.append("- 未请求成本估算（`include_cost=false`）；本工具不提供实时商业报价。")
    elif cost_available and isinstance(cost_item, Mapping):
        det = cost_item.get("details") or {}
        unit = det.get("unit_cost") or {}
        total = det.get("total_cost") or {}
        md.append(
            f"- **参数化参考估算（{resolved_process}，{material_id or '—'}，q={cost_quantity}）**：单价约 "
            f"**{_fmt(cost_item.get('value'), 2)} {cost_item.get('unit')}**"
            + (f"（区间 {_fmt(unit.get('min'))}–{_fmt(unit.get('max'))}）" if unit.get("min") is not None else "")
            + (f"，总价约 {_fmt(total.get('mid'))}（区间 {_fmt(total.get('min'))}–{_fmt(total.get('max'))}）" if total.get("mid") is not None else "")
            + "。"
        )
        md.append(f"- ⚠ 声明：{det.get('disclaimer') or '公开经验参考估算，非实时商业报价，实际价格以加工厂核价为准'}")
        md.append(f"- 依据：{cost_item.get('basis')}")
        md.append(f"- 不确定性：{cost_item.get('uncertainty')}")
    else:
        msg = cost_item.get("message") if isinstance(cost_item, Mapping) else "缺几何或材料，无法估算"
        md.append(f"- 成本参考估算：**unavailable** —— {msg}")
        md.append("- 声明：不编造任何价格数字；如缺少支持工艺/材料参数则诚实不可用。")
    md.append("")
    md.append("### 4.2 应力参考")
    if load_case is None:
        md.append("- 未提供标准载荷工况（`load_case`），**未执行应力 / 变形计算**；本工具不执行 3D 有限元（FEA），绝不给出伪造应力数字。")
    elif stress_available and isinstance(stress_item, Mapping):
        det = stress_item.get("details") or {}
        sres = det.get("results") if isinstance(det.get("results"), Mapping) else {}
        max_defl = sres.get("max_deflection_mm", det.get("max_deflection_mm"))
        sf = sres.get("safety_factor", det.get("safety_factor"))
        md.append(f"- **一阶材料力学解析参考**：{stress_item.get('message')}")
        md.append(
            f"- 数值：最大应力 {_fmt(sres.get('max_stress_mpa', stress_item.get('value')), 3)} MPa"
            + (f" · 最大挠度/伸长 {_fmt(max_defl, 4)} mm" if max_defl is not None else "")
            + (f" · 安全系数 {_fmt(sf, 3)}" if sf is not None else "")
            + f" · 求解器 `{det.get('solver') or 'analytical_beam_theory'}`"
        )
        md.append(f"- ⚠ 声明：{det.get('disclaimer') or '仅为材料力学一阶解析公式参考，未执行 3D 有限元网格求解，未计入应力集中/圆角/局部屈曲/各向异性'}")
        md.append("- 非 3D FEA：本结果不是有限元网格解，仅可用于数量级初判与方案对比。")
    else:
        msg = stress_item.get("message") if isinstance(stress_item, Mapping) else "载荷工况输入非法或不可用"
        md.append(f"- 应力参考：**unavailable** —— {msg}")
    md.append("")

    md.append("## 5. 变更记录")
    md.append("")
    if revs:
        md.append("| 版本 | 日期 | 作者 | 变更说明 |")
        md.append("|---|---|---|---|")
        for r in revs:
            md.append(f"| {_cell(r['version'])} | {_cell(r['date'])} | {_cell(r['author'])} | {_cell(r['description'])} |")
    else:
        md.append("- 初版（无历史变更记录）。")
    md.append("")

    limitations = [
        "几何数值（包围盒、体积、表面积、质心、孔/圆角）来自真实 STEP B-rep（OCCT）或 STL 网格实测；缺失时诚实 unavailable。",
        "材料密度为公开典型参考值（带区间），实际批号、填充/改性、温湿度会造成波动；质量估算非实测称重。",
        "工程规则知识库阈值为离线工程经验参考值，不是标准条文或设计许用值（" + KB_DISCLAIMER + "）",
        "成本为透明参数化参考估算（is_estimate=true），非实时商业报价；实际以加工厂核价为准。",
        "应力/变形为一阶材料力学解析参考（solver=analytical_beam_theory），未执行 3D 有限元网格求解，未计入应力集中、圆角、孔缺口、局部屈曲与各向异性。",
        "本说明书未包含公差尺寸链分析、疲劳/热/振动/冲击/腐蚀等专项分析；如需请另行委托或使用装配说明书的公差链流程。",
        "本说明书由离线确定性生成器自动生成，不替代正式工程图纸、工艺文件与第三方复核。",
    ]
    md.append("## 6. 局限性与声明")
    md.append("")
    for lim in limitations:
        md.append(f"- {lim}")
    md.append("")
    md.append("---")
    md.append("")
    md.append("*本设计说明书由真实几何实测与工程规则知识库自动汇总（离线、确定性）。*")
    md.append("")

    markdown = "\n".join(md)
    geometry_report = {
        "status": geom.get("status"),
        "source": geom.get("source"),
        "message": geom.get("message"),
        "volume_mm3": geom.get("volume_mm3"),
        "surface_area_mm2": geom.get("surface_area_mm2"),
        "bbox_size_mm": geom.get("bbox_size_mm"),
        "bbox_min_mm": geom.get("bbox_min_mm"),
        "bbox_max_mm": geom.get("bbox_max_mm"),
        "center_of_mass_mm": geom.get("center_of_mass_mm"),
        "solid_count": geom.get("solid_count"),
        "watertight": geom.get("watertight"),
        "shape_valid": geom.get("shape_valid"),
        "holes_count": len(geom.get("holes") or []) if isinstance(geom.get("holes"), list) else 0,
        "fillet_count": len(geom.get("fillet_radii") or []) if isinstance(geom.get("fillet_radii"), list) else 0,
    }
    return {
        "ok": True,
        "module": MODULE,
        "generator": GENERATOR,
        "schema_version": SCHEMA_VERSION,
        "part_name": part_name_s,
        "drawing_number": drawing_no,
        "date": date_s,
        "markdown": markdown,
        "markdown_bytes": len(markdown.encode("utf-8")),
        "markdown_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "report": {
            "part_name": part_name_s,
            "drawing_number": drawing_no,
            "date": date_s,
            "design_intent": intent or None,
            "material": {
                "id": material.get("id"),
                "name": material.get("name"),
                "density_g_cm3": material.get("density_g_cm3"),
                "density_range_g_cm3": material.get("density_range_g_cm3"),
            }
            if material
            else None,
            "process": proc,
            "geometry": geometry_report,
            "mass": mass_item if isinstance(mass_item, Mapping) else None,
            "kb": {
                "executed": kb_report is not None,
                "summary": kb_summary,
                "hits": kb_report.get("hits") if kb_report is not None else [],
                "metrics": kb_metrics,
                "metric_sources": kb_sources,
                "disclaimer": KB_DISCLAIMER,
            },
            "cost": {
                "requested": bool(include_cost),
                "available": cost_available,
                "item": cost_item if isinstance(cost_item, Mapping) else None,
            },
            "stress": {
                "requested": load_case is not None,
                "available": stress_available,
                "is_3d_fea": False,
                "solver": ((stress_item or {}).get("details") or {}).get("solver") if isinstance(stress_item, Mapping) else None,
                "results": (((stress_item or {}).get("details") or {}).get("results") if isinstance(stress_item, Mapping) else None),
                "item": stress_item if isinstance(stress_item, Mapping) else None,
            },
            "advisor_summary": res.get("summary"),
            "revisions": revs,
            "limitations": limitations,
        },
        "warnings": warn_list,
    }


__all__ = ["MODULE", "generate_design_report"]
