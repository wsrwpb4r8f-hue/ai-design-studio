"""D4-3 装配说明 Markdown（Assembly Guide）：基于真实装配体 / 零件列表与干涉检查结果。

数据来源（全部真实调用，零手写数字）：
  * ``ais.assembly.interference.check_interference`` —— 真实 AABB 预筛 + OCCT B-rep 求交/最小距离；
  * ``ais.assembly.bom.build_bom`` —— 真实几何实测 + 材料密度库结构化 BOM 与总重；
  * 可选 ``ais.assembly.tolerance.analyze_tolerance_stack`` —— 1D 公差尺寸链 WC / RSS 分析；
  * ``ais.engineering.knowledge_base`` —— 装配与配合规则引用（带来源说明）。

输出确定性 Markdown：零件清单表、建议装配顺序与步骤、紧固件/配合提醒、干涉与公差链
检查摘要、验收要点与安全提示。空零件列表 → ``EMPTY_PARTS``；非法零件 → ``INVALID_PARTS``。
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping, Sequence

from ais.docs_gen.common import GENERATOR, SCHEMA_VERSION, resolve_date
from ais.docs_gen.errors import DocsGenError

MODULE = "docs_gen_assembly_guide"

FASTENER_KEYWORDS = (
    "螺栓",
    "螺钉",
    "螺丝",
    "螺母",
    "垫圈",
    "弹垫",
    "平垫",
    "销钉",
    "销",
    "铆钉",
    "screw",
    "bolt",
    "nut",
    "washer",
    "fastener",
    "rivet",
    "pin",
)

_FIT_RULE_IDS = (
    "fit_iso273_clearance_hole",
    "fit_printed_mating_clearance",
    "fit_edge_distance_min",
    "fit_hole_shaft_tolerance_bands",
    "fit_sliding_clearance_typical",
    "fit_press_fit_interference",
    "fit_washer_face_spotface",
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


def _is_fastener(name: str, part_number: str | None, spec_notes: str) -> bool:
    hay = " ".join(x for x in (name or "", part_number or "", spec_notes or "") if x).lower()
    if not hay:
        return False
    for kw in FASTENER_KEYWORDS:
        if len(kw) <= 2 and kw.isascii():
            if re.search(rf"\b{re.escape(kw)}(s|es)?\b", hay):
                return True
        elif kw in hay:
            return True
    return False


def _pair_text(pr: Mapping[str, Any] | None) -> str:
    if pr is None:
        return "未形成零件对（单件装配）"
    st = pr.get("status")
    if st == "interference":
        return (
            f"⚠ 干涉：重叠体积 {_fmt(pr.get('overlap_volume_mm3'), 4)} mm³，"
            f"穿透深度约 {_fmt(pr.get('penetration_depth_mm'), 4)} mm"
        )
    if st == "contact":
        return f"贴合/接触：最小间隙 {_fmt(pr.get('min_clearance_mm'), 4)} mm（≤ 接触容差 0.05 mm）"
    if st == "clear":
        gap = pr.get("min_clearance_mm")
        if gap is None:
            gap = pr.get("aabb_min_gap_mm")
        basis = "B-rep 最小距离" if pr.get("min_clearance_mm") is not None else "AABB 预筛间隙"
        return f"无干涉（{basis} {_fmt(gap, 4)} mm）"
    reason = pr.get("reason") or "几何不可用"
    return f"无法判定（unavailable）：{reason}"


def generate_assembly_guide(
    parts: Sequence[Any],
    *,
    assembly_name: str = "装配体",
    tolerance_stack: Mapping[str, Any] | None = None,
    date: str | None = None,
    sandbox_config: Any | None = None,
) -> dict[str, Any]:
    """Generate a structured Markdown assembly guide from a real assembly part list."""
    if not isinstance(assembly_name, str) or not assembly_name.strip():
        raise DocsGenError("INVALID_ASSEMBLY_NAME", "assembly_name must be a non-empty string")
    assembly_name = assembly_name.strip()
    date_s = resolve_date(date)
    if isinstance(parts, (str, bytes, Mapping)) or not isinstance(parts, Sequence) or len(parts) == 0:
        raise DocsGenError("EMPTY_PARTS", "parts must be a non-empty list of part objects with part_id")

    from ais.assembly.bom import build_bom
    from ais.assembly.interference import check_interference, normalize_parts

    try:
        norm = normalize_parts(parts)
    except ValueError as exc:
        raise DocsGenError("INVALID_PARTS", str(exc)) from None

    try:
        inter = check_interference(norm)
        bom = build_bom(norm, sandbox_config=sandbox_config)
    except DocsGenError:
        raise
    except ValueError as exc:
        raise DocsGenError("INVALID_PARTS", str(exc)) from None

    tol_result: dict[str, Any] | None = None
    if tolerance_stack is not None:
        if not isinstance(tolerance_stack, Mapping) or "dimensions" not in tolerance_stack:
            raise DocsGenError(
                "INVALID_TOLERANCE_STACK",
                "tolerance_stack must be an object with a 'dimensions' list (ToleranceDimension objects)",
            )
        from ais.assembly.tolerance import ToleranceInputError, analyze_tolerance_stack

        try:
            tol_result = analyze_tolerance_stack(
                tolerance_stack["dimensions"],
                target_min_mm=tolerance_stack.get("target_min_mm"),
                target_max_mm=tolerance_stack.get("target_max_mm"),
                sigma_level=tolerance_stack.get("sigma_level", 3.0),
            )
        except ToleranceInputError as exc:
            raise DocsGenError("INVALID_TOLERANCE_STACK", str(exc)) from None
        except (TypeError, ValueError) as exc:
            raise DocsGenError("INVALID_TOLERANCE_STACK", f"{type(exc).__name__}: {exc}") from None

    # ---- part metadata ------------------------------------------------------
    meta_by_id: dict[str, dict[str, Any]] = {}
    order_index: dict[str, int] = {}
    for i, pm in enumerate(inter["parts"]):
        meta_by_id[pm["part_id"]] = pm
        order_index[pm["part_id"]] = i
    base_id = max(
        order_index,
        key=lambda pid: (
            float(meta_by_id[pid]["volume_mm3"]) if meta_by_id[pid].get("volume_mm3") is not None else -1.0,
            -order_index[pid],
        ),
    )
    fastener_ids = {
        p.part_id for p in norm if _is_fastener(p.name, p.part_number, p.spec_notes)
    }
    non_fastener_others = [
        p.part_id for p in norm if p.part_id != base_id and p.part_id not in fastener_ids
    ]
    non_fastener_others.sort(
        key=lambda pid: (
            -(float(meta_by_id[pid]["volume_mm3"]) if meta_by_id[pid].get("volume_mm3") is not None else -1.0),
            order_index[pid],
        )
    )
    fastener_order = [p.part_id for p in norm if p.part_id in fastener_ids]

    def _pair_with(pid: str, other: str) -> dict[str, Any] | None:
        for pr in inter["pairs"]:
            if {pr["part_a"], pr["part_b"]} == {pid, other}:
                return pr
        return None

    steps: list[dict[str, Any]] = []

    def add_step(action: str, part_id: str | None = None, **extra: Any) -> None:
        entry: dict[str, Any] = {"step": len(steps) + 1, "part_id": part_id, "action": action}
        entry.update(extra)
        steps.append(entry)

    # Step 1: datum / base part
    bm = meta_by_id[base_id]
    tr = bm.get("transform") or {}
    tvec = tr.get("translation") or [0.0, 0.0, 0.0]
    rvec = tr.get("rotation_deg") or [0.0, 0.0, 0.0]
    bbox_sz = (bm.get("world_aabb") or {}).get("size")
    add_step(
        f"放置装配基准件 **{bm['name']}**（`{base_id}`）×{bm.get('quantity', 1)}："
        f"按世界坐标平移 ({_fmt(tvec[0])}, {_fmt(tvec[1])}, {_fmt(tvec[2])}) mm、"
        f"旋转 ({_fmt(rvec[0])}, {_fmt(rvec[1])}, {_fmt(rvec[2])})° 定位到夹具/工作台；"
        f"核对基准面贴合与方向（包围盒 {_fmt(bbox_sz[0]) if bbox_sz else '—'} × "
        f"{_fmt(bbox_sz[1]) if bbox_sz else '—'} × {_fmt(bbox_sz[2]) if bbox_sz else '—'} mm）。",
        part_id=base_id,
        role="base",
    )

    for pid in non_fastener_others:
        pm = meta_by_id[pid]
        tr = pm.get("transform") or {}
        tvec = tr.get("translation") or [0.0, 0.0, 0.0]
        rvec = tr.get("rotation_deg") or [0.0, 0.0, 0.0]
        pr = _pair_with(pid, base_id)
        mat = pm.get("material_id") or "未指定材料"
        add_step(
            f"安装 **{pm['name']}**（`{pid}`）×{pm.get('quantity', 1)}（材料：{mat}）："
            f"平移 ({_fmt(tvec[0])}, {_fmt(tvec[1])}, {_fmt(tvec[2])}) mm、"
            f"旋转 ({_fmt(rvec[0])}, {_fmt(rvec[1])}, {_fmt(rvec[2])})° 就位；"
            f"与基准 `{base_id}` 的干涉检查：{_pair_text(pr)}。",
            part_id=pid,
            role="assembly",
            pair_status=pr.get("status") if pr else None,
        )

    for pid in fastener_order:
        pm = meta_by_id[pid]
        pr = _pair_with(pid, base_id)
        add_step(
            f"紧固件安装 **{pm['name']}**（`{pid}`）×{pm.get('quantity', 1)}："
            f"先手拧预紧，再按对角/十字交替顺序分 2–3 次逐步拧紧（扭矩值按紧固件规格/设计文件，"
            f"本工具不编造扭矩数值）；拧紧后复核贴合与无干涉（与基准 `{base_id}`：{_pair_text(pr)}）。",
            part_id=pid,
            role="fastener",
            pair_status=pr.get("status") if pr else None,
        )

    add_step(
        f"总检：按第 4 节复跑干涉检查（当前结果 `{inter['summary']['result']}`），"
        "确认无工具遗留、运动件无卡滞、紧固件防松标记完整。",
        part_id=None,
        role="final_check",
    )

    # ---- Markdown -----------------------------------------------------------
    md: list[str] = []
    md.append(f"# 装配说明书（Assembly Guide）— {assembly_name}")
    md.append("")
    md.append(f"- 文档生成：{date_s} · 生成器 `{GENERATOR}`（模块 K / D4）")
    md.append(f"- 零件数：{inter['summary']['part_count']} · 去重合并后 BOM 行数：{bom['total_rows']} · 总数量：{bom['total_quantity']}")
    md.append("- 数据依据：真实 STEP/STL 几何实测 + OCCT B-rep 干涉检查 + 材料密度库；本说明书不替代正式图纸与工艺文件。")
    md.append("")

    md.append("## 1. 零件清单（BOM）")
    md.append("")
    md.append("| No. | 零件号 | 名称 | 材料 | 数量 | 单件体积 mm³ | 包围盒 mm | 单件质量 g | 小计 g | 状态 |")
    md.append("|---:|---|---|---|---:|---:|---|---:|---:|---|")
    for r in bom["rows"]:
        bbox = r.get("bbox_size_mm")
        bbox_txt = " × ".join(_fmt(x, 2) for x in bbox) if isinstance(bbox, (list, tuple)) and len(bbox) == 3 else "—"
        mat = r.get("material_name") or r.get("material_id") or "未指定"
        md.append(
            f"| {r['row_no']} | {_cell(r['part_number'])} | {_cell(r['name'])} | {_cell(mat)} | {r['quantity']} | "
            f"{_fmt(r.get('unit_volume_mm3'), 2)} | {bbox_txt} | {_fmt(r.get('unit_mass_g'), 2)} | "
            f"{_fmt(r.get('subtotal_mass_g'), 2)} | {r['status']} |"
        )
    md.append("")
    if bom["total_mass_known_g"] is not None:
        rng = bom.get("total_mass_range_known_g")
        rng_txt = f"（材料密度区间包络 {_fmt(rng[0])}–{_fmt(rng[1])} g）" if isinstance(rng, list) and len(rng) == 2 else ""
        md.append(f"- 已知总质量（典型密度）：**{_fmt(bom['total_mass_known_g'])} g**{rng_txt}；缺数据行：{bom['incomplete_items_count']} 行。")
    else:
        md.append(f"- 总质量未计算（缺几何或材料）；缺数据行：{bom['incomplete_items_count']} 行。")
    md.append("- 口径：质量 = 实测体积 × 材料典型参考密度（实际批号有波动）；incomplete 行不计入总重、绝不编 0 g。")
    if bom.get("warnings"):
        md.append("- BOM 警告：" + "；".join(str(w) for w in bom["warnings"]))
    md.append("")

    md.append("## 2. 建议装配顺序与步骤")
    md.append("")
    md.append(f"建议顺序原则：先以体积最大的零件 **{bm['name']}**（`{base_id}`）作为定位基准，再装其余结构件，最后装紧固件。")
    md.append("")
    for st in steps:
        md.append(f"{st['step']}. {st['action']}")
    md.append("")

    md.append("## 3. 紧固件与配合提醒")
    md.append("")
    if fastener_order:
        md.append("- 识别到的紧固件：")
        for pid in fastener_order:
            pm = meta_by_id[pid]
            md.append(
                f"  - {pm['name']}（`{pid}`）× {pm.get('quantity', 1)}"
                + (f" · 备注：{pm['spec_notes']}" if pm.get("spec_notes") else "")
            )
        md.append("  - 紧固顺序：对角/十字交替分次拧紧；扭矩以紧固件规格/设计文件为准（本工具不编造扭矩值）。")
    else:
        md.append("- 未在零件名 / 零件号 / 备注中识别到标准紧固件；若装配使用螺栓、螺钉、垫圈或销，请按正式图纸核对规格与数量。")
    # material-driven fit reminders (real material library process tags)
    from ais.engineering.materials import get_material

    mats = sorted({(p.material_id or "") for p in norm if p.material_id})
    if mats:
        md.append("- 材料与工艺配合提示（材料库典型标签）：")
        for mid in mats:
            mat = get_material(mid)
            if mat is None:
                md.append(f"  - `{mid}`：材料库无此 id，无法给出工艺提示。")
                continue
            procs = "、".join(mat.get("typical_processes") or []) or "未标注"
            md.append(
                f"  - `{mid}`（{mat['name']}）：典型工艺 {procs}；{mat.get('processes_note') or ''}".rstrip("；")
            )
    else:
        md.append("- 所有零件均未指定 material_id，未给出材料相关配合提示。")
    # knowledge-base assembly-fit rules (real KB, with source notes)
    try:
        from ais.engineering.knowledge_base import get_rule

        md.append("- 装配与配合参考规则（工程规则知识库，离线经验参考值，实际以车间工艺卡/试件为准）：")
        for rid in _FIT_RULE_IDS:
            rule = get_rule(rid)
            if not rule:
                continue
            md.append(
                f"  - `{rule['rule_id']}` {rule['title']}：推荐范围 {rule['recommended_range']}；"
                f"来源：{rule['source_note']}"
            )
    except Exception:  # pragma: no cover - KB 导入失败不应阻断装配说明
        md.append("- 工程规则知识库不可用，未附加配合参考规则。")
    if tol_result is not None:
        md.append(
            f"- 公差链：名义间隙 {_fmt(tol_result.get('nominal_gap_mm'), 4)} mm，"
            f"WC 区间 [{_fmt(tol_result.get('wc_min_mm'), 4)}, {_fmt(tol_result.get('wc_max_mm'), 4)}] mm，"
            f"RSS 区间 [{_fmt(tol_result.get('rss_min_mm'), 4)}, {_fmt(tol_result.get('rss_max_mm'), 4)}] mm。"
        )
    else:
        md.append("- 公差链：未提供公差链输入（dimensions），本说明书未执行 1D 公差尺寸链分析（不等于通过）。")
    md.append("")

    md.append("## 4. 干涉与公差链检查结果摘要")
    md.append("")
    isum = inter["summary"]
    counts = isum["counts"]
    md.append(
        f"- 干涉检查结论：**{isum['result']}**（interference_free={str(isum['interference_free']).lower()}, "
        f"complete={str(isum['complete']).lower()}）"
    )
    md.append(
        f"- 零件对统计：共 {isum['pair_count']} 对 —— 干涉 {counts['interference']} / 贴合接触 {counts['contact']} / "
        f"无干涉 {counts['clear']} / 不可用 {counts['unavailable']}；AABB 预筛排除 {isum['aabb_pruned_count']} 对，"
        f"执行 B-rep 精确求交/距离 {isum['narrow_phase_executed_count']} 对。"
    )
    md.append(
        f"- 判定阈值：重叠体积 > {inter['tolerances']['overlap_volume_threshold_mm3']} mm³ 记干涉；"
        f"最小间隙 ≤ {inter['tolerances']['contact_tolerance_mm']} mm 记贴合接触；"
        f"旋转顺序 `{inter['tolerances']['rotation_order']}`。"
    )
    if isum.get("warnings"):
        md.append("- 警告：" + "；".join(str(w) for w in isum["warnings"]))
    non_clear = [pr for pr in inter["pairs"] if pr.get("status") != "clear"]
    if non_clear:
        md.append("")
        md.append("| 零件对 | 状态 | 重叠体积 mm³ | 穿透深度 mm | 最小间隙 mm | AABB 最小间隙 mm | 说明 |")
        md.append("|---|---|---:|---:|---:|---:|---|")
        for pr in non_clear:
            detail = pr.get("reason") or pr.get("method") or ""
            md.append(
                f"| {_cell(pr['part_a'])} ↔ {_cell(pr['part_b'])} | {pr.get('status')} | "
                f"{_fmt(pr.get('overlap_volume_mm3'), 4)} | {_fmt(pr.get('penetration_depth_mm'), 4)} | "
                f"{_fmt(pr.get('min_clearance_mm'), 4)} | {_fmt(pr.get('aabb_min_gap_mm'), 4)} | {_cell(detail)} |"
            )
    else:
        md.append(f"- 全部 {isum['pair_count']} 对零件均判为 clear（无干涉、无贴合接触、无不可用）。")
    md.append("")
    md.append("### 公差链检查（1D 尺寸链）")
    md.append("")
    if tol_result is None:
        md.append("- 未提供 `tolerance_stack` 输入，未执行 1D 公差尺寸链分析（不报通过、不编造结果）。")
    else:
        md.append(
            f"- 尺寸数 {tol_result.get('dimension_count')} · 名义间隙 {_fmt(tol_result.get('nominal_gap_mm'), 4)} mm · "
            f"σ 倍数 {_fmt(tol_result.get('sigma_level'), 2)}"
        )
        md.append(
            f"- Worst-Case：中值 {_fmt(tol_result.get('wc_mid_mm'), 4)} ± {_fmt(tol_result.get('wc_tol_mm'), 4)} mm → "
            f"区间 [{_fmt(tol_result.get('wc_min_mm'), 4)}, {_fmt(tol_result.get('wc_max_mm'), 4)}] mm"
        )
        md.append(
            f"- RSS：区间 [{_fmt(tol_result.get('rss_min_mm'), 4)}, {_fmt(tol_result.get('rss_max_mm'), 4)}] mm"
        )
        if tol_result.get("target_check") is not None:
            md.append(
                f"- 目标判定：WC {'通过' if tol_result.get('wc_pass') else '不通过'}，"
                f"RSS {'通过' if tol_result.get('rss_pass') else '不通过'}，"
                f"最小余量 {_fmt(tol_result.get('wc_margin_mm'), 4)} mm（WC）"
            )
        md.append(f"- 说明：{tol_result.get('disclaimer')}")
    md.append("")

    md.append("## 5. 验收要点")
    md.append("")
    if counts["interference"] == 0:
        md.append(f"- [x] 干涉检查：0 对干涉（结果 `{isum['result']}`）")
    else:
        md.append(f"- [ ] 干涉检查：{counts['interference']} 对干涉未解决（见上表），必须消除后复检")
        for pair in isum.get("interference_pairs") or []:
            md.append(f"  - 干涉对：{pair[0]} ↔ {pair[1]}")
    if counts["unavailable"] == 0:
        md.append("- [x] 所有零件对均完成真实 B-rep 判定（0 对 unavailable）")
    else:
        md.append(f"- [ ] {counts['unavailable']} 对零件对几何不可用（unavailable），需补齐 STEP 后复检 —— 不得视为通过")
    if counts["contact"] > 0:
        md.append(f"- [ ] 贴合/接触对 {counts['contact']} 对（最小间隙 ≤ 0.05 mm）：确认夹紧/紧固后无松动")
    if bom["status"] == "complete":
        md.append(f"- [x] BOM 数据完整（{bom['total_rows']} 行，总数量 {bom['total_quantity']}）")
    else:
        md.append(f"- [ ] BOM 不完整：{bom['incomplete_items_count']} 行缺几何或材料，需补齐后更新质量")
    if bom["total_mass_known_g"] is not None:
        md.append(f"- [ ] 称重核对：理论已知总质量 {_fmt(bom['total_mass_known_g'])} g（首次装配建议实称比对）")
    if tol_result is None:
        md.append("- [ ] 公差链未分析：如需验证配合间隙，请提供尺寸链输入后复跑")
    else:
        tc = tol_result.get("target_check")
        if tc is None:
            md.append("- [ ] 公差链已计算但未设目标区间：请按图纸规格核对 WC / RSS 区间")
        else:
            ok = bool(tol_result.get("wc_pass")) and bool(tol_result.get("rss_pass"))
            mark = "x" if ok else " "
            md.append(f"- [{mark}] 公差链目标判定：WC={'通过' if tol_result.get('wc_pass') else '不通过'} / RSS={'通过' if tol_result.get('rss_pass') else '不通过'}")
    md.append("- [ ] 外观检查：无毛刺、无油污、无磕碰；配合面清洁")
    md.append("- [ ] 功能检查：运动件无卡滞、紧固件防松标记完整、关键尺寸按图纸抽检")
    md.append("")

    md.append("## 6. 安全提示")
    md.append("")
    md.append("- 装配前切断设备电源 / 气源并执行上锁挂牌（如涉及）；佩戴护目镜与防滑手套。")
    md.append("- 重件（> 20 kg）使用起吊设备并确认吊点；禁止徒手搬运超重零件。")
    md.append("- 紧固扭矩以紧固件规格与设计文件为准；拧紧时避免工具打滑伤手。")
    md.append("- 清洁剂 / 螺纹胶等化学品按 SDS 在通风环境使用；装配完成后清理现场，防止工具遗留。")
    md.append("- 首次通电或运动测试前确认防护罩/急停有效；异常立即停机检查。")
    md.append("")
    md.append("---")
    md.append("")
    md.append("*本装配说明书由真实几何检查结果自动生成（离线、确定性），不替代正式工程图纸、工艺卡与安全规范。*")
    md.append("")

    markdown = "\n".join(md)
    summary = {
        "part_count": isum["part_count"],
        "row_count": bom["total_rows"],
        "total_quantity": bom["total_quantity"],
        "interference_result": isum["result"],
        "interference_passed": bool(isum["passed"]),
        "interference_counts": dict(counts),
        "bom_status": bom["status"],
        "bom_incomplete_items": bom["incomplete_items_count"],
        "total_mass_known_g": bom["total_mass_known_g"],
        "fastener_part_ids": fastener_order,
        "steps": len(steps),
        "base_part_id": base_id,
        "tolerance_chain_checked": tol_result is not None,
        "tolerance_passed": (
            (bool(tol_result.get("wc_pass")) and bool(tol_result.get("rss_pass")))
            if (tol_result is not None and tol_result.get("target_check") is not None)
            else None
        ),
    }
    summary["ready_for_acceptance"] = bool(
        summary["interference_passed"]
        and summary["bom_status"] == "complete"
        and summary["tolerance_passed"] is not False
    )

    return {
        "ok": True,
        "module": MODULE,
        "generator": GENERATOR,
        "schema_version": SCHEMA_VERSION,
        "assembly_name": assembly_name,
        "date": date_s,
        "markdown": markdown,
        "markdown_bytes": len(markdown.encode("utf-8")),
        "markdown_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "summary": summary,
        "steps": steps,
        "bom": bom,
        "interference": inter,
        "tolerance_stack": tol_result,
    }


__all__ = ["MODULE", "FASTENER_KEYWORDS", "generate_assembly_guide"]
