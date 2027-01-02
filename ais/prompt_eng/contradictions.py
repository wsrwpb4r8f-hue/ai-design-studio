"""D2-② 需求矛盾检查（Contradiction Detection，确定性规则引擎）。

⚠️ 口径声明
-----------
* 全部阈值是**工程经验参考值**（公开 DFM 指南/车间常识的离线整理），不是标准条文、
  许用值或仿真结论；本引擎**不做 FEA、不做工艺承诺**。
* 规则只「检测 + 给量化依据 + 给可执行建议」，**绝不静默吞掉矛盾，也绝不自动修改
  用户参数**：输入状态不会被改动，每条矛盾都带 ``auto_applied: false``。
* 每条矛盾统一结构::

      {
        "rule_id": str, "title": str,
        "severity": "critical" | "warn",
        "fields": [冲突字段…],
        "quantitative_basis": str,     # 量化依据（带具体数字/阈值）
        "message": str,                # 一句话人话
        "suggestions": [str, …],       # 可执行的消解建议
        "auto_applied": False
      }

共 18 条规则，覆盖：薄壁 vs 承载/压力、高精度 vs 工艺、防水 vs 密封槽/开口/多孔工艺、
小孔深径比/微孔、可拆卸 vs 永久连接、外径/内径/壁厚几何、材料-工艺不匹配、成本下限、
批量经济性、壁厚低于工艺最小壁厚。
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from ais.prompt_eng.schema import (
    JOIN_LABELS,
    MATERIAL_FAMILY,
    MATERIAL_LABELS,
    MATERIAL_TYPICAL_PROCESSES,
    PROCESS_LABELS,
    validate_state,
)

__all__ = ["detect_contradictions", "RULE_IDS", "CONTRADICTION_DISCLAIMER"]

CONTRADICTION_DISCLAIMER = (
    "规则引擎仅基于字段阈值检测常见工程矛盾（阈值为工程经验参考值，非标准条文/非仿真结果）；"
    "只给建议，不修改任何用户参数。"
)

# 薄壁 vs 承载：经验最小壁厚阶梯（kg → mm）
_LOAD_TABLE_POLYMER: tuple[tuple[float, float], ...] = ((50.0, 4.0), (20.0, 3.0), (5.0, 2.0), (0.0, 1.2))
_LOAD_TABLE_METAL: tuple[tuple[float, float], ...] = ((50.0, 3.0), (20.0, 2.0), (5.0, 1.2), (0.0, 0.8))

# 薄壁 vs 压力：经验最小壁厚阶梯（MPa → mm）
_PRESSURE_TABLE_POLYMER: tuple[tuple[float, float], ...] = ((1.0, 3.0), (0.3, 2.0), (0.0, 1.5))
_PRESSURE_TABLE_METAL: tuple[tuple[float, float], ...] = ((1.0, 2.0), (0.3, 1.5), (0.0, 1.0))

# 工艺可达一般公差（mm）：(触发下限, 判 critical 上限, 典型一般公差)
_TOLERANCE_TABLE: dict[str, tuple[float, float, float]] = {
    "fdm_3d_print": (0.2, 0.05, 0.3),
    "sheet_metal": (0.1, 0.05, 0.2),
    "injection_molding": (0.1, 0.05, 0.15),
}

# 单件成本经验下限（CNY，含装夹/编程摊销；不是报价）
_COST_FLOOR: dict[str, float] = {
    "cnc_milling": 30.0,
    "fdm_3d_print": 3.0,
    "sheet_metal": 8.0,
    "injection_molding": 1.0,
}

# 壁厚 vs 工艺最小可制造壁厚：(判 critical 下限, 推荐下限, 说明)
_MIN_WALL_TABLE: dict[str, tuple[float, float, str]] = {
    "fdm_3d_print": (0.8, 1.2, "FDM 典型最小可打印壁厚 0.8 mm（2 圈 × 0.4 mm 线宽），推荐 ≥ 1.2 mm"),
    "cnc_milling": (0.5, 0.8, "CNC 薄壁 0.5 mm 以下易振颤/变形，推荐 ≥ 0.8 mm"),
    "injection_molding": (0.5, 0.8, "注塑壁厚 0.5 mm 以下易短射，推荐 ≥ 0.8 mm"),
}


def _family(state: Mapping[str, Any]) -> str:
    material = state.get("material")
    if material:
        return MATERIAL_FAMILY[material]
    process = state.get("process")
    if process == "fdm_3d_print":
        return "polymer"
    if process in ("cnc_milling", "sheet_metal"):
        return "metal"
    return "unknown"


def _c(
    rule_id: str,
    title: str,
    severity: str,
    fields: list[str],
    basis: str,
    message: str,
    suggestions: list[str],
) -> dict[str, Any]:
    return {
        "rule_id": rule_id,
        "title": title,
        "severity": severity,
        "fields": fields,
        "quantitative_basis": basis,
        "message": message,
        "suggestions": suggestions,
        "auto_applied": False,
    }


def _step_required(value: float, table: tuple[tuple[float, float], ...]) -> float:
    for threshold, required in table:
        if value >= threshold:
            return required
    return table[-1][1]


# --------------------------------------------------------------------------- #
# 规则实现
# --------------------------------------------------------------------------- #
def _rule_thin_wall_vs_load(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    wall = s.get("wall_thickness_mm")
    load = s.get("load_kg")
    if wall is None or load is None or load <= 0:
        return []
    family = _family(s)
    is_metal = family == "metal"
    required = _step_required(load, _LOAD_TABLE_METAL if is_metal else _LOAD_TABLE_POLYMER)
    if wall >= required - 1e-9:
        return []
    severity = "critical" if wall <= 0.6 * required + 1e-9 else "warn"
    kind = "金属类" if is_metal else "塑料类/FDM（含未指定材料的保守口径）"
    basis = (
        f"壁厚 {wall:g} mm 低于按承载 {load:g} kg 推得的经验下限 {required:g} mm"
        f"（{kind}，工程经验参考）；壁厚/下限 = {wall / required:.2f}×"
    )
    return [
        _c(
            "THIN_WALL_VS_LOAD",
            "超薄壁厚与高承载冲突",
            severity,
            ["wall_thickness_mm", "load_kg"],
            basis,
            f"壁厚 {wall:g} mm 对 {load:g} kg 承载偏薄（经验下限 {required:g} mm），静载/冲击下易失稳或断裂。",
            [
                f"把壁厚提高到 ≥ {required:g} mm，或增加加强筋 / 缩短悬臂跨度",
                "改用更高强度材料或 CNC 金属方案（同壁厚承载力更高）",
                "承载为冲击或疲劳工况时请留安全系数并做真实强度校核（本引擎不做 FEA）",
            ],
        )
    ]


def _rule_thin_wall_vs_pressure(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    wall = s.get("wall_thickness_mm")
    pressure = s.get("pressure_mpa")
    if wall is None or pressure is None or pressure <= 0:
        return []
    family = _family(s)
    is_metal = family == "metal"
    required = _step_required(pressure, _PRESSURE_TABLE_METAL if is_metal else _PRESSURE_TABLE_POLYMER)
    if wall >= required - 1e-9:
        return []
    severity = "critical" if wall <= 0.6 * required + 1e-9 else "warn"
    kind = "金属类" if is_metal else "塑料类/FDM（含未指定材料的保守口径）"
    basis = (
        f"壁厚 {wall:g} mm 低于按工作压力 {pressure:g} MPa 推得的经验下限 {required:g} mm"
        f"（{kind}，工程经验参考）；壁厚/下限 = {wall / required:.2f}×"
    )
    return [
        _c(
            "THIN_WALL_VS_PRESSURE",
            "超薄壁厚与高压冲突",
            severity,
            ["wall_thickness_mm", "pressure_mpa"],
            basis,
            f"壁厚 {wall:g} mm 承受 {pressure:g} MPa 偏薄（经验下限 {required:g} mm），有鼓胀/渗漏/爆裂风险。",
            [
                f"把承压壁厚提高到 ≥ {required:g} mm，或降低工作压力",
                "承压件改为金属 CNC / 加外部加强箍，并做实际水压/气压试验",
                "塑料件考虑层间强度与蠕变，不要按短时静压估算",
            ],
        )
    ]


def _rule_waterproof_no_seal_groove(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    if s.get("waterproof") is True and s.get("seal_groove") is False:
        return [
            _c(
                "WATERPROOF_NO_SEAL_GROOVE",
                "防水要求与无密封槽冲突",
                "critical",
                ["waterproof", "seal_groove"],
                "waterproof = true 且 seal_groove = false：要求密封防水，却明确不设密封槽，O 圈/密封垫无定位与压缩空间。",
                "要求防水但明确无密封槽，密封件无法可靠定位与压缩，长期使用必然渗漏。",
                [
                    "增加 O 圈槽 / 密封垫沟槽（注明槽深、槽宽与压缩率）",
                    "或改用密封胶/灌封/超声焊接等整体密封方案并做防水测试",
                    "明确防水等级（如 IP65 / IP67）与测试条件",
                ],
            )
        ]
    return []


def _rule_waterproof_seal_unspecified(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    if s.get("waterproof") is True and "seal_groove" not in s:
        return [
            _c(
                "WATERPROOF_SEAL_UNSPECIFIED",
                "防水要求未说明密封结构",
                "warn",
                ["waterproof", "seal_groove"],
                "waterproof = true 但未提供 seal_groove（有/无密封槽）信息，无法判断密封方案是否成立。",
                "要求防水但没有说明密封槽/密封结构，需要补充确认。",
                [
                    "补充说明是否有密封槽 / O 圈槽 / 密封垫，以及密封面结构",
                    "补充目标防水等级与测试标准（如 IP65 / IP67）",
                ],
            )
        ]
    return []


def _rule_waterproof_open_enclosure(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    if s.get("waterproof") is not True:
        return []
    openings = s.get("enclosure_openings")
    if openings is None or openings < 1:
        return []
    severity = "critical" if openings >= 3 else "warn"
    return [
        _c(
            "WATERPROOF_OPEN_ENCLOSURE",
            "防水要求与开口外壳冲突",
            severity,
            ["waterproof", "enclosure_openings"],
            f"waterproof = true 且 enclosure_openings = {openings}（≥ 1 处开口）：开口是直接进水通道，需逐处密封处理。",
            f"要求防水但外壳有 {openings} 处开口，未做密封处理会直接漏水。",
            [
                "改用防水接头 / 密封过线塞 / 密封圈压盖，或减少开口数量",
                "改用全封闭外壳并把接口移到密封腔内",
                "每个开口单独做密封验证（防水等级与测试条件）",
            ],
        )
    ]


def _rule_waterproof_porous_fdm(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    if s.get("waterproof") is True and s.get("process") == "fdm_3d_print":
        return [
            _c(
                "WATERPROOF_POROUS_FDM",
                "FDM 打印件与防水要求冲突",
                "warn",
                ["waterproof", "process"],
                "process = fdm_3d_print 且 waterproof = true：FDM 熔融沉积层间易留孔隙，未做后处理（涂层/浸渗/密封槽+O 圈）难以持续防水。",
                "FDM 打印件本身层间有孔隙，直接当防水外壳风险高。",
                [
                    "关键密封面改 CNC / 注塑，或增加密封槽 + O 圈并后处理（浸渗/涂层）",
                    "打印参数提高壁圈数、降低层高，但仍需实测防水等级",
                ],
            )
        ]
    return []


def _rule_tight_tolerance_vs_process(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    tol = s.get("tolerance_mm")
    process = s.get("process")
    if tol is None or process not in _TOLERANCE_TABLE:
        return []
    warn_below, crit_below, typical = _TOLERANCE_TABLE[process]
    if tol >= warn_below - 1e-12:
        return []
    severity = "critical" if tol <= crit_below + 1e-12 else "warn"
    label = PROCESS_LABELS[process]
    ratio = typical / tol if tol > 0 else float("inf")
    basis = (
        f"要求公差 ±{tol:g} mm；{label} 典型一般公差约 ±{typical:g} mm，"
        f"低于 ±{warn_below:g} mm 视为超出常规能力（±{crit_below:g} mm 及以下判 critical）；"
        f"要求精度约为典型一般公差的 {ratio:.1f}×"
    )
    suggestions = [
        "改用 CNC 铣削（金属或工程塑料）以获得 ±0.01 mm 级精度",
        f"放宽非配合尺寸公差到 ±{typical:g} mm，只保留关键配合面后加工",
        "与加工方确认工艺能力并明确关键尺寸与检测方法（本引擎不做工艺承诺）",
    ]
    if process != "fdm_3d_print":
        suggestions[0] = "核对工艺可达公差，必要时把关键尺寸改为 CNC 精加工或后处理"
    return [
        _c(
            "TIGHT_TOLERANCE_VS_PROCESS",
            f"高精度公差与{label}工艺冲突",
            severity,
            ["tolerance_mm", "process"],
            basis,
            f"要求 ±{tol:g} mm，{label}常规只能稳定达到约 ±{typical:g} mm，公差过严。",
            suggestions,
        )
    ]


def _rule_cnc_tolerance_beyond_typical(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    tol = s.get("tolerance_mm")
    if s.get("process") == "cnc_milling" and tol is not None and tol < 0.005 - 1e-12:
        return [
            _c(
                "CNC_TOLERANCE_BEYOND_TYPICAL",
                "公差严于常规 CNC 经济精度",
                "warn",
                ["tolerance_mm", "process"],
                f"要求 ±{tol:g} mm < 0.005 mm：常规三轴 CNC 典型一般 ±0.05 mm、精密 ±0.01 mm，±0.005 mm 以下需精密磨削/慢走丝/恒温检测。",
                f"±{tol:g} mm 已超出常规 CNC 经济精度，成本和工期会显著上升。",
                [
                    "把公差放宽到 ±0.01 mm（精密 CNC）或标注仅关键尺寸严控",
                    "超精密尺寸安排磨削/慢走丝并做恒温测量",
                ],
            )
        ]
    return []


def _rule_small_hole_deep_ratio(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    hole = s.get("hole_diameter_mm")
    plate = s.get("plate_thickness_mm")
    if hole is None or plate is None or hole <= 0:
        return []
    ratio = plate / hole
    if s.get("process") == "fdm_3d_print":
        warn_t, crit_t, proc_label = 2.0, 5.0, PROCESS_LABELS["fdm_3d_print"]
    else:
        warn_t, crit_t, proc_label = 4.0, 8.0, PROCESS_LABELS.get(s.get("process") or "", "通用机加工")
    if ratio <= warn_t + 1e-12:
        return []
    severity = "critical" if ratio > crit_t + 1e-12 else "warn"
    basis = (
        f"板厚 {plate:g} mm ÷ 孔径 {hole:g} mm = 深径比 {ratio:.2f}，超过 {proc_label} 阈值 {warn_t:g}"
        f"（> {crit_t:g} 判 critical；工程经验参考）"
    )
    return [
        _c(
            "SMALL_HOLE_DEEP_RATIO",
            "小孔径与厚板深径比超限",
            severity,
            ["hole_diameter_mm", "plate_thickness_mm"],
            basis,
            f"孔径 {hole:g} mm 要穿透 {plate:g} mm 板，深径比 {ratio:.2f} 超限，排屑/偏斜/断钻头风险高。",
            [
                f"减小板厚到 ≤ {warn_t * hole:g} mm，或把孔径增大到 ≥ {plate / warn_t:.2f} mm",
                "改从两侧对钻 / 分级扩孔，或改用线切割 / 电火花（EDM）",
                "在图纸上标注深孔公差与允许的偏斜量",
            ],
        )
    ]


def _rule_micro_hole_below_process(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    hole = s.get("hole_diameter_mm")
    if hole is None or hole <= 0:
        return []
    process = s.get("process")
    if process == "fdm_3d_print" and hole < 1.0:
        return [
            _c(
                "MICRO_HOLE_BELOW_PROCESS",
                "微孔低于 FDM 可稳定成型孔径",
                "warn",
                ["hole_diameter_mm", "process"],
                f"孔径 {hole:g} mm < 1.0 mm：FDM 常见喷嘴 0.4 mm，小孔缩孔/椭圆/堵孔明显。",
                f"孔径 {hole:g} mm 对 FDM 太小，成型不稳定。",
                ["孔径放大到 ≥ 1.0 mm 后钻孔/铰孔，或打印后二次加工", "改 CNC / 激光打孔"],
            )
        ]
    if process == "cnc_milling" and hole < 0.5:
        return [
            _c(
                "MICRO_HOLE_BELOW_PROCESS",
                "微孔低于常规钻削下限",
                "warn",
                ["hole_diameter_mm", "process"],
                f"孔径 {hole:g} mm < 0.5 mm：低于常规钻头/立铣刀稳定加工下限。",
                f"孔径 {hole:g} mm 对常规 CNC 过小，易断刀且难测量。",
                ["改用微孔钻/激光/电火花并确认可达性", "孔径放大到 ≥ 0.5 mm 或改结构"],
            )
        ]
    return []


def _rule_removable_vs_permanent_join(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    if s.get("removable") is True and s.get("permanent_join") in JOIN_LABELS:
        join = s["permanent_join"]
        return [
            _c(
                "REMOVABLE_VS_PERMANENT_JOIN",
                "可拆卸要求与永久连接方式冲突",
                "critical",
                ["removable", "permanent_join"],
                f"removable = true 与 permanent_join = {join}（{JOIN_LABELS[join]}）直接冲突：永久连接后无法无损拆装。",
                f"要求可拆卸，但连接方式写的是「{JOIN_LABELS[join]}」，两者矛盾。",
                [
                    "改用螺钉 / 卡扣 / 销钉 / 快拆夹具等可拆连接",
                    "若必须永久连接，则删除「可拆卸」要求并说明维修策略",
                ],
            )
        ]
    return []


def _rule_outer_le_inner(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    od = s.get("outer_diameter_mm")
    id_ = s.get("inner_diameter_mm")
    if od is not None and id_ is not None and od <= id_ + 1e-12:
        radial = (od - id_) / 2.0
        return [
            _c(
                "OUTER_DIAMETER_NOT_GREATER_THAN_INNER",
                "外径不大于内径（几何矛盾）",
                "critical",
                ["outer_diameter_mm", "inner_diameter_mm"],
                f"外径 Ø{od:g} mm ≤ 内径 Ø{id_:g} mm：径向壁厚 = (外径 − 内径)/2 = {radial:g} mm ≤ 0，几何不成立。",
                f"外径 Ø{od:g} mm 不大于内径 Ø{id_:g} mm，零件没有壁厚。",
                [
                    "核对内外径是否写反（外径必须 > 内径）",
                    f"若内径 Ø{id_:g} mm 正确，外径至少改为 > {id_:g} mm（建议留 ≥ 2×最小壁厚）",
                ],
            )
        ]
    return []


def _rule_radial_wall_too_thin(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    od = s.get("outer_diameter_mm")
    id_ = s.get("inner_diameter_mm")
    if od is not None and id_ is not None and od > id_ + 1e-12:
        radial = (od - id_) / 2.0
        if radial < 0.5 - 1e-12:
            return [
                _c(
                    "RADIAL_WALL_TOO_THIN",
                    "内外径推得的径向壁厚过薄",
                    "warn",
                    ["outer_diameter_mm", "inner_diameter_mm"],
                    f"外径 Ø{od:g} mm、内径 Ø{id_:g} mm → 径向壁厚 {radial:g} mm < 0.5 mm（薄壁经验下限）。",
                    f"内外径只差 {od - id_:g} mm，径向壁厚 {radial:g} mm 过薄。",
                    ["增大外径或减小内径，使径向壁厚 ≥ 0.5 mm（按工艺推荐 ≥ 0.8–1.2 mm）"],
                )
            ]
    return []


def _rule_wall_exceeds_outer_radius(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    wall = s.get("wall_thickness_mm")
    od = s.get("outer_diameter_mm")
    if wall is not None and od is not None and wall >= od / 2.0 - 1e-12:
        return [
            _c(
                "WALL_EXCEEDS_OUTER_RADIUS",
                "壁厚占满外径半径（几何矛盾）",
                "critical",
                ["wall_thickness_mm", "outer_diameter_mm"],
                f"壁厚 {wall:g} mm ≥ 外径 Ø{od:g} mm 的半径 {od / 2.0:g} mm：内径将 ≤ 0。",
                f"壁厚 {wall:g} mm 已占满外径 Ø{od:g} mm 的半径，没有内孔空间。",
                ["减小壁厚或增大外径，确保壁厚 < 外径/2"],
            )
        ]
    return []


def _rule_material_process_mismatch(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    material = s.get("material")
    process = s.get("process")
    if not material or not process:
        return []
    allowed = MATERIAL_TYPICAL_PROCESSES[material]
    if process in allowed:
        return []
    family = MATERIAL_FAMILY[material]
    if (family == "metal" and process in ("fdm_3d_print", "injection_molding")) or (
        family == "polymer" and process == "sheet_metal"
    ):
        severity = "critical"
    else:
        severity = "warn"
    allowed_labels = "、".join(PROCESS_LABELS[p] for p in allowed)
    basis = (
        f"材料「{MATERIAL_LABELS[material]}」（{'金属' if family == 'metal' else '高分子'}）"
        f"与工艺「{PROCESS_LABELS[process]}」不匹配；该材料常见工艺：{allowed_labels}"
    )
    return [
        _c(
            "MATERIAL_PROCESS_MISMATCH",
            "材料与工艺不匹配",
            severity,
            ["material", "process"],
            basis,
            f"{MATERIAL_LABELS[material]} 通常不适合 {PROCESS_LABELS[process]}。",
            [
                f"改用匹配工艺：{allowed_labels}",
                "或改用与当前工艺匹配的材料（如 CNC → 6061 铝合金 / 304 不锈钢；FDM → PLA / PETG）",
            ],
        )
    ]


def _rule_cost_below_process_floor(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    cost = s.get("cost_target_cny")
    process = s.get("process")
    if cost is None or process not in _COST_FLOOR:
        return []
    floor = _COST_FLOOR[process]
    if cost >= floor - 1e-12:
        return []
    severity = "critical" if cost < 0.5 * floor + 1e-12 else "warn"
    return [
        _c(
            "COST_BELOW_PROCESS_FLOOR",
            "目标成本低于工艺经验下限",
            severity,
            ["cost_target_cny", "process"],
            f"目标成本 {cost:g} 元低于 {PROCESS_LABELS[process]} 单件经验下限 {floor:g} 元（含装夹/编程摊销；工程经验参考，非报价）。",
            f"目标 {cost:g} 元对 {PROCESS_LABELS[process]} 偏低，实际报价很可能超预算。",
            [
                "放宽成本目标或简化结构（减少装夹面/孔位/公差数量）",
                "批量足够大时评估注塑 / 标准件方案，或改用更低成本工艺",
                "向加工方索取真实报价核算（本引擎不做商业报价）",
            ],
        )
    ]


def _rule_batch_vs_process(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    batch = s.get("batch_size")
    process = s.get("process")
    if batch is None or not process:
        return []
    if process == "injection_molding" and batch < 300:
        return [
            _c(
                "BATCH_VS_PROCESS",
                "注塑批量过小（模具费难摊销）",
                "warn",
                ["batch_size", "process"],
                f"批量 {batch} 件 < 300 件：注塑模具费一次性投入大，单件摊销偏高（工程经验参考）。",
                f"批量只有 {batch} 件，注塑开模不划算。",
                ["批量 < 300 件建议改 FDM / CNC / 钣金 等免开模工艺", "或确认可接受模具摊销后的单件成本"],
            )
        ]
    if process in ("fdm_3d_print", "cnc_milling", "sheet_metal") and batch >= 1000:
        return [
            _c(
                "BATCH_VS_PROCESS",
                "大批量使用单件加工工艺效率低",
                "warn",
                ["batch_size", "process"],
                f"批量 {batch} 件 ≥ 1000 件，而 {PROCESS_LABELS[process]} 属单件/小批量工艺；批量 ≥ 1000 件通常评估注塑/压铸/冲压（经验阈值）。",
                f"{batch} 件大批量用 {PROCESS_LABELS[process]} 效率低、单件成本高。",
                ["评估注塑 / 压铸 / 冲压 / 挤出等批量工艺", "或把批量拆分为小批验证后再决定量产工艺"],
            )
        ]
    return []


def _rule_wall_below_process_minimum(s: Mapping[str, Any]) -> list[dict[str, Any]]:
    wall = s.get("wall_thickness_mm")
    process = s.get("process")
    if wall is None or process not in _MIN_WALL_TABLE:
        return []
    crit, recommend, note = _MIN_WALL_TABLE[process]
    if wall >= recommend - 1e-12:
        return []
    severity = "critical" if wall < crit - 1e-12 else "warn"
    return [
        _c(
            "WALL_BELOW_PROCESS_MINIMUM",
            "壁厚低于工艺可制造下限",
            severity,
            ["wall_thickness_mm", "process"],
            f"壁厚 {wall:g} mm < {PROCESS_LABELS[process]} 推荐最小壁厚 {recommend:g} mm（{note}；< {crit:g} mm 判 critical）。",
            f"壁厚 {wall:g} mm 低于 {PROCESS_LABELS[process]} 的可制造下限 {recommend:g} mm。",
            [f"把壁厚增加到 ≥ {recommend:g} mm", "或改用可做更薄壁的工艺（如钣金 / CNC 金属）并复核刚强度"],
        )
    ]


_RULES: tuple[tuple[str, Callable[[Mapping[str, Any]], list[dict[str, Any]]]], ...] = (
    ("THIN_WALL_VS_LOAD", _rule_thin_wall_vs_load),
    ("THIN_WALL_VS_PRESSURE", _rule_thin_wall_vs_pressure),
    ("WATERPROOF_NO_SEAL_GROOVE", _rule_waterproof_no_seal_groove),
    ("WATERPROOF_SEAL_UNSPECIFIED", _rule_waterproof_seal_unspecified),
    ("WATERPROOF_OPEN_ENCLOSURE", _rule_waterproof_open_enclosure),
    ("WATERPROOF_POROUS_FDM", _rule_waterproof_porous_fdm),
    ("TIGHT_TOLERANCE_VS_PROCESS", _rule_tight_tolerance_vs_process),
    ("CNC_TOLERANCE_BEYOND_TYPICAL", _rule_cnc_tolerance_beyond_typical),
    ("SMALL_HOLE_DEEP_RATIO", _rule_small_hole_deep_ratio),
    ("MICRO_HOLE_BELOW_PROCESS", _rule_micro_hole_below_process),
    ("REMOVABLE_VS_PERMANENT_JOIN", _rule_removable_vs_permanent_join),
    ("OUTER_DIAMETER_NOT_GREATER_THAN_INNER", _rule_outer_le_inner),
    ("RADIAL_WALL_TOO_THIN", _rule_radial_wall_too_thin),
    ("WALL_EXCEEDS_OUTER_RADIUS", _rule_wall_exceeds_outer_radius),
    ("MATERIAL_PROCESS_MISMATCH", _rule_material_process_mismatch),
    ("COST_BELOW_PROCESS_FLOOR", _rule_cost_below_process_floor),
    ("BATCH_VS_PROCESS", _rule_batch_vs_process),
    ("WALL_BELOW_PROCESS_MINIMUM", _rule_wall_below_process_minimum),
)

RULE_IDS: tuple[str, ...] = tuple(rid for rid, _fn in _RULES)


def detect_contradictions(state: Mapping[str, Any]) -> dict[str, Any]:
    """对需求状态做矛盾检查（不修改输入；返回结构化结果）。"""
    canonical = validate_state(dict(state) if isinstance(state, Mapping) else state)
    contradictions: list[dict[str, Any]] = []
    for _rid, fn in _RULES:
        for item in fn(canonical):
            item["auto_applied"] = False
            contradictions.append(item)
    critical = sum(1 for c in contradictions if c["severity"] == "critical")
    warn = sum(1 for c in contradictions if c["severity"] == "warn")
    return {
        "has_critical": critical > 0,
        "has_warn": warn > 0,
        "count": len(contradictions),
        "critical_count": critical,
        "warn_count": warn,
        "contradictions": contradictions,
        "checked_rules": list(RULE_IDS),
        "rules_checked": len(RULE_IDS),
        "state_unchanged": True,
        "auto_fix_applied": False,
        "disclaimer": CONTRADICTION_DISCLAIMER,
    }
