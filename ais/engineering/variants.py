"""Phase 2 收口：多方案结构变体（真实拓扑不同）+ 工程顾问透明打分 + 确定性改参解析。

本模块提供纯逻辑层（零外部调用、零 LLM）：

  * **结构上真不同的方案族**（每个方案都是真实 ``build123d`` 脚本，只能在断网沙箱里
    由 ``Build123dAdapter.build`` 执行并导出 ``part.step`` + ``part.stl``）::

        mounting_plate（100×60×8 mm，4×Ø6 孔）：
          - baseline_solid      A 基准实心型：矩形带孔板 + 外角 R5 圆角
          - lightweight_pocket  B 轻量化减重槽型：中央真实穿透减重口袋（圆角矩形）
                                + 周边筋边框
          - stiffened_boss      C 加强凸台型：4 个孔位周围真实加厚安装凸台（boss）
        l_bracket（80×50×8 底板 + 80×8×60 立板）：
          - l_bracket_plain     无加强筋
          - l_bracket_gusset    带真实三角形加强筋（gusset）

  * **透明打分表**（``score_advisor_report``）：直接吃 ``ais.engineering.advisor.analyze``
    的真实 STEP+STL 报告，逐项摊开权重 / 公式 / 依据；按 ``goal``
    （``balanced | lightweight | cnc_friendly | print_friendly``）切权重。
    **诚实红线**：``status == "unavailable"`` 的项（``fea_stress`` /
    ``interference_check`` / ``cost_estimate``，以及无 STL 时的悬垂等）绝不按 0 分
    计入：从分母排除、归一化剩余有效权重，并单列 ``excluded_unavailable_items[]``
    与 ``coverage_ratio``。

  * **确定性改参解析**（``parse_param_edit``）：零 LLM 规则解析常见中英文指令
    （「把孔径改成 8」「厚度改 10」「长度 120」「hole_d=8」「set hole_d to 8」…），
    无法识别的词/子句诚实报错（``ParamEditError``），绝不乱猜。
"""

from __future__ import annotations

import math
import re
from typing import Any, Mapping, Sequence

from ais.engineering.advisor import (
    CNC_DEEP_HOLE_RATIO,
    FDM_RECOMMENDED_WALL_MM,
    FDM_SMALL_HOLE_MM,
)

# ---------------------------------------------------------------------------
# 打分锚点（全部是「显式写明的假设」，可调，不是行业标准）
# ---------------------------------------------------------------------------
MASS_SAVING_FULL_SCORE_FRACTION: float = 0.30
"""材料利用率满分锚点：相对名义实心毛坯节省 30% 体积即 100 分（显式假设）。"""
FILLET_FULL_SCORE_RADIUS_MM: float = 3.0
"""CNC 圆角满分锚点：R3（对应 Ø6 立铣刀半径）及以上 100 分（显式假设）。"""
FDM_OVERHANG_FULL_PENALTY_FRACTION: float = 0.10
"""FDM 悬垂惩罚锚点：需支撑悬垂面积占表面积 10% 时该分项 0 分（显式假设）。"""

GOAL_IDS: tuple[str, ...] = ("balanced", "lightweight", "cnc_friendly", "print_friendly")

GOAL_LABELS: dict[str, str] = {
    "balanced": "均衡（几何/质量/工艺性折中）",
    "lightweight": "轻量化（重点看材料/质量效率）",
    "cnc_friendly": "CNC 加工友好（包络/深孔/圆角/装夹）",
    "print_friendly": "FDM 3D 打印友好（打印床/壁厚/悬垂/小孔）",
}

# ---------------------------------------------------------------------------
# 真实 build123d 脚本（在断网沙箱里执行；仅用白名单 import）
# 注意：脚本不得调用 export_step/export_stl/open 等（L0 静态检查禁止），
# 导出由沙箱 runner 在任务目录内完成。
# ---------------------------------------------------------------------------
MOUNTING_PLATE_BASELINE_SCRIPT = '''from build123d import *

PARAMS = {
    "length": 100.0,
    "width": 60.0,
    "thickness": 8.0,
    "hole_d": 6.0,
    "hole_inset": 10.0,
    "corner_r": 5.0,
}


def build(params):
    L = params["length"]
    W = params["width"]
    T = params["thickness"]
    d = params["hole_d"]
    inset = params["hole_inset"]
    r = params["corner_r"]

    with BuildPart() as bp:
        with BuildSketch():
            Rectangle(L, W)
            with Locations(
                (inset - L / 2, inset - W / 2),
                (L - inset - L / 2, inset - W / 2),
                (inset - L / 2, W - inset - W / 2),
                (L - inset - L / 2, W - inset - W / 2),
            ):
                Circle(d / 2, mode=Mode.SUBTRACT)
        extrude(amount=T)
        if r > 0:
            fillet(bp.edges().filter_by(Axis.Z), radius=r)
    return bp.part
'''

MOUNTING_PLATE_LIGHTWEIGHT_SCRIPT = '''from build123d import *

PARAMS = {
    "length": 100.0,
    "width": 60.0,
    "thickness": 8.0,
    "hole_d": 6.0,
    "hole_inset": 10.0,
    "corner_r": 5.0,
    "pocket_rib": 6.0,
    "pocket_corner_r": 4.0,
}


def build(params):
    L = params["length"]
    W = params["width"]
    T = params["thickness"]
    d = params["hole_d"]
    inset = params["hole_inset"]
    r = params["corner_r"]
    rib = params["pocket_rib"]
    pr = params["pocket_corner_r"]
    pw = L - 2 * (inset + d / 2 + rib)
    ph = W - 2 * (inset + d / 2 + rib)

    with BuildPart() as bp:
        with BuildSketch():
            Rectangle(L, W)
            with Locations(
                (inset - L / 2, inset - W / 2),
                (L - inset - L / 2, inset - W / 2),
                (inset - L / 2, W - inset - W / 2),
                (L - inset - L / 2, W - inset - W / 2),
            ):
                Circle(d / 2, mode=Mode.SUBTRACT)
            if pr > 0:
                RectangleRounded(pw, ph, pr, mode=Mode.SUBTRACT)
            else:
                Rectangle(pw, ph, mode=Mode.SUBTRACT)
        extrude(amount=T)
        if r > 0:
            fillet(bp.edges().filter_by(Axis.Z), radius=r)
    return bp.part
'''

MOUNTING_PLATE_BOSS_SCRIPT = '''from build123d import *

PARAMS = {
    "length": 100.0,
    "width": 60.0,
    "thickness": 8.0,
    "hole_d": 6.0,
    "hole_inset": 10.0,
    "corner_r": 5.0,
    "boss_d": 14.0,
    "boss_height": 3.0,
}


def build(params):
    L = params["length"]
    W = params["width"]
    T = params["thickness"]
    d = params["hole_d"]
    inset = params["hole_inset"]
    r = params["corner_r"]
    bd = params["boss_d"]
    bh = params["boss_height"]
    xy = [
        (inset - L / 2, inset - W / 2),
        (L - inset - L / 2, inset - W / 2),
        (inset - L / 2, W - inset - W / 2),
        (L - inset - L / 2, W - inset - W / 2),
    ]

    with BuildPart() as bp:
        with BuildSketch():
            Rectangle(L, W)
            with Locations(*xy):
                Circle(d / 2, mode=Mode.SUBTRACT)
        extrude(amount=T)
        if r > 0:
            fillet(bp.edges().filter_by(Axis.Z), radius=r)
        if bh > 0:
            with Locations(*[(x, y, T) for x, y in xy]):
                Cylinder(bd / 2, bh, align=(Align.CENTER, Align.CENTER, Align.MIN))
            with Locations(*[(x, y, (T + bh) / 2) for x, y in xy]):
                Cylinder(d / 2, T + bh + 2, mode=Mode.SUBTRACT)
    return bp.part
'''

L_BRACKET_PLAIN_SCRIPT = '''from build123d import *

PARAMS = {
    "length": 80.0,
    "base_width": 50.0,
    "base_thickness": 8.0,
    "total_height": 60.0,
    "plate_thickness": 8.0,
    "hole_d": 5.0,
    "hole_x1": 20.0,
    "hole_x2": 60.0,
    "hole_y": 25.0,
    "upper_hole_z": 35.0,
}


def build(params):
    L = params["length"]
    W = params["base_width"]
    T = params["base_thickness"]
    H = params["total_height"]
    P = params["plate_thickness"]
    d = params["hole_d"]
    x1 = params["hole_x1"]
    x2 = params["hole_x2"]
    y = params["hole_y"]
    uz = params["upper_hole_z"]

    with BuildPart() as bp:
        Box(L, W, T, align=(Align.MIN, Align.MIN, Align.MIN))
        Box(L, P, H, align=(Align.MIN, Align.MIN, Align.MIN))
        with Locations((x1, y, T / 2), (x2, y, T / 2)):
            Cylinder(d / 2, T, mode=Mode.SUBTRACT)
        with Locations((x1, P / 2, uz), (x2, P / 2, uz)):
            Cylinder(d / 2, P, rotation=(90, 0, 0), mode=Mode.SUBTRACT)
    return bp.part
'''

L_BRACKET_GUSSET_SCRIPT = '''from build123d import *

PARAMS = {
    "length": 80.0,
    "base_width": 50.0,
    "base_thickness": 8.0,
    "total_height": 60.0,
    "plate_thickness": 8.0,
    "hole_d": 5.0,
    "hole_x1": 20.0,
    "hole_x2": 60.0,
    "hole_y": 25.0,
    "upper_hole_z": 35.0,
    "gusset_thickness": 6.0,
    "gusset_leg": 25.0,
}


def build(params):
    L = params["length"]
    W = params["base_width"]
    T = params["base_thickness"]
    H = params["total_height"]
    P = params["plate_thickness"]
    d = params["hole_d"]
    x1 = params["hole_x1"]
    x2 = params["hole_x2"]
    y = params["hole_y"]
    uz = params["upper_hole_z"]
    gt = params["gusset_thickness"]
    leg = params["gusset_leg"]

    with BuildPart() as bp:
        Box(L, W, T, align=(Align.MIN, Align.MIN, Align.MIN))
        Box(L, P, H, align=(Align.MIN, Align.MIN, Align.MIN))
        plane = Plane(origin=(L / 2 - gt / 2, 0, 0), x_dir=(0, 1, 0), z_dir=(1, 0, 0))
        with BuildSketch(plane):
            Polygon((P, T), (P + leg, T), (P, T + leg), align=None)
        extrude(amount=gt)
        with Locations((x1, y, T / 2), (x2, y, T / 2)):
            Cylinder(d / 2, T, mode=Mode.SUBTRACT)
        with Locations((x1, P / 2, uz), (x2, P / 2, uz)):
            Cylinder(d / 2, P, rotation=(90, 0, 0), mode=Mode.SUBTRACT)
    return bp.part
'''

# ---------------------------------------------------------------------------
# 方案族注册表
# ---------------------------------------------------------------------------
FAMILIES: dict[str, dict[str, Any]] = {
    "mounting_plate": {
        "title": "带孔安装板（mounting_plate）",
        "summary": "100×60×8 mm 安装板，四角 4×Ø6 通孔（孔中心距两边 10 mm），外角 R5 圆角",
        "part_type": "mounting_plate",
        "base_params": {
            "length": 100.0,
            "width": 60.0,
            "thickness": 8.0,
            "hole_d": 6.0,
            "hole_inset": 10.0,
            "corner_r": 5.0,
        },
        "bounds": {
            "length": (10.0, 500.0),
            "width": (10.0, 500.0),
            "thickness": (1.0, 100.0),
            "hole_d": (1.0, 20.0),
            "hole_inset": (0.5, 50.0),
            "corner_r": (0.0, 20.0),
            "pocket_rib": (1.0, 40.0),
            "pocket_corner_r": (0.0, 20.0),
            "boss_d": (1.0, 40.0),
            "boss_height": (0.0, 20.0),
        },
        "variant_order": ("baseline_solid", "lightweight_pocket", "stiffened_boss"),
        "variants": {
            "baseline_solid": {
                "label": "A 基准实心型（baseline_solid）",
                "description": "基础矩形带孔板 + 外角圆角：4×通孔、无减重、无凸台，作为对比基准。",
                "topology_features": [
                    "矩形板 100×60×8 mm",
                    "4×Ø6 通孔（沿 Z）",
                    "4 个外角 R5 圆角",
                ],
                "extra_params": {},
                "script": MOUNTING_PLATE_BASELINE_SCRIPT,
            },
            "lightweight_pocket": {
                "label": "B 轻量化减重槽型（lightweight_pocket）",
                "description": "中央真实穿透减重口袋（圆角矩形通槽）+ 周边筋边框；去掉核心材料，体积/质量明显下降，孔位边框保留。",
                "topology_features": [
                    "矩形板 100×60×8 mm",
                    "4×Ø6 通孔（沿 Z，位于周边筋边框）",
                    "中央真实穿透减重口袋（圆角矩形，四边留筋 rib）",
                    "4 个外角 R5 圆角",
                ],
                "extra_params": {"pocket_rib": 6.0, "pocket_corner_r": 4.0},
                "script": MOUNTING_PLATE_LIGHTWEIGHT_SCRIPT,
            },
            "stiffened_boss": {
                "label": "C 加强凸台型（stiffened_boss）",
                "description": "4 个孔位周围真实加厚安装凸台（boss，Ø14×3 mm 高，贯通孔穿过凸台）：孔周承压/支承面加厚，结构更厚重（刚度收益未经 FEA 验证）。",
                "topology_features": [
                    "矩形板 100×60×8 mm",
                    "4×Ø6 通孔（沿 Z，贯穿凸台，孔深 11 mm）",
                    "4×Ø14×3 mm 安装凸台（boss，融合在板顶面）",
                    "4 个外角 R5 圆角",
                ],
                "extra_params": {"boss_d": 14.0, "boss_height": 3.0},
                "script": MOUNTING_PLATE_BOSS_SCRIPT,
            },
        },
        "aliases": {
            "长度": "length",
            "长": "length",
            "板长": "length",
            "总长": "length",
            "宽度": "width",
            "宽": "width",
            "板宽": "width",
            "厚度": "thickness",
            "厚": "thickness",
            "板厚": "thickness",
            "孔径": "hole_d",
            "孔直径": "hole_d",
            "通孔直径": "hole_d",
            "圆孔直径": "hole_d",
            "孔的直径": "hole_d",
            "孔径大小": "hole_d",
            "孔边距": "hole_inset",
            "孔中心距": "hole_inset",
            "边距": "hole_inset",
            "孔距边": "hole_inset",
            "孔到边": "hole_inset",
            "圆角": "corner_r",
            "圆角半径": "corner_r",
            "倒圆半径": "corner_r",
            "槽边框宽度": "pocket_rib",
            "边框宽度": "pocket_rib",
            "减重槽边宽": "pocket_rib",
            "槽边宽": "pocket_rib",
            "筋宽": "pocket_rib",
            "槽圆角": "pocket_corner_r",
            "减重槽圆角": "pocket_corner_r",
            "槽圆角半径": "pocket_corner_r",
            "凸台直径": "boss_d",
            "凸台外径": "boss_d",
            "凸台高度": "boss_height",
            "凸台高": "boss_height",
        },
    },
    "l_bracket": {
        "title": "L 形支架（l_bracket）",
        "summary": "80×50×8 底板 + 80×8×60 立板，底板 2×Ø5 通孔 + 立板 2×Ø5 通孔",
        "part_type": "l_bracket",
        "base_params": {
            "length": 80.0,
            "base_width": 50.0,
            "base_thickness": 8.0,
            "total_height": 60.0,
            "plate_thickness": 8.0,
            "hole_d": 5.0,
            "hole_x1": 20.0,
            "hole_x2": 60.0,
            "hole_y": 25.0,
            "upper_hole_z": 35.0,
        },
        "bounds": {
            "length": (10.0, 500.0),
            "base_width": (10.0, 500.0),
            "base_thickness": (1.0, 100.0),
            "total_height": (2.0, 500.0),
            "plate_thickness": (1.0, 100.0),
            "hole_d": (1.0, 30.0),
            "hole_x1": (0.0, 80.0),
            "hole_x2": (0.0, 80.0),
            "hole_y": (0.0, 50.0),
            "upper_hole_z": (0.0, 60.0),
            "gusset_thickness": (1.0, 40.0),
            "gusset_leg": (1.0, 200.0),
        },
        "variant_order": ("l_bracket_plain", "l_bracket_gusset"),
        "variants": {
            "l_bracket_plain": {
                "label": "L 支架 无加强筋（l_bracket_plain）",
                "description": "底板 ∪ 立板 + 底板 2 孔 + 立板 2 孔，无加强筋。",
                "topology_features": [
                    "底板 80×50×8 mm",
                    "立板 80×8×60 mm",
                    "底板 2×Ø5 通孔（沿 Z）+ 立板 2×Ø5 通孔（沿 Y）",
                    "无加强筋",
                ],
                "extra_params": {},
                "script": L_BRACKET_PLAIN_SCRIPT,
            },
            "l_bracket_gusset": {
                "label": "L 支架 带三角形加强筋（l_bracket_gusset）",
                "description": "底板 ∪ 立板 + 内角中央真实三角形加强筋（gusset，厚 6 mm、直角边 25 mm），体积/表面积更大、弯折根部更厚实（刚度收益未经 FEA 验证）。",
                "topology_features": [
                    "底板 80×50×8 mm",
                    "立板 80×8×60 mm",
                    "三角形加强筋（gusset）：直角边 25 mm × 厚 6 mm（居中于 X）",
                    "底板 2×Ø5 通孔（沿 Z）+ 立板 2×Ø5 通孔（沿 Y）",
                ],
                "extra_params": {"gusset_thickness": 6.0, "gusset_leg": 25.0},
                "script": L_BRACKET_GUSSET_SCRIPT,
            },
        },
        "aliases": {
            "长度": "length",
            "总长": "length",
            "板长": "length",
            "底板宽度": "base_width",
            "底板宽": "base_width",
            "底板厚度": "base_thickness",
            "底板厚": "base_thickness",
            "底厚": "base_thickness",
            "总高": "total_height",
            "总高度": "total_height",
            "高度": "total_height",
            "高": "total_height",
            "立板厚度": "plate_thickness",
            "立板厚": "plate_thickness",
            "竖板厚度": "plate_thickness",
            "竖板厚": "plate_thickness",
            "孔径": "hole_d",
            "孔直径": "hole_d",
            "通孔直径": "hole_d",
            "圆孔直径": "hole_d",
            "孔的直径": "hole_d",
            "孔x1": "hole_x1",
            "孔x2": "hole_x2",
            "孔y": "hole_y",
            "上孔高": "upper_hole_z",
            "上孔高度": "upper_hole_z",
            "加强筋厚度": "gusset_thickness",
            "加强筋厚": "gusset_thickness",
            "筋厚": "gusset_thickness",
            "加强筋长度": "gusset_leg",
            "加强筋边长": "gusset_leg",
            "筋长": "gusset_leg",
            "加强筋大小": "gusset_leg",
        },
    },
}

FAMILY_ORDER: tuple[str, ...] = ("mounting_plate", "l_bracket")


# ---------------------------------------------------------------------------
# 方案族查询 / 参数校验
# ---------------------------------------------------------------------------
def list_families() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for fid in FAMILY_ORDER:
        fam = FAMILIES[fid]
        out.append(
            {
                "family": fid,
                "title": fam["title"],
                "summary": fam["summary"],
                "variants": [
                    {
                        "variant_id": vid,
                        "label": fam["variants"][vid]["label"],
                        "description": fam["variants"][vid]["description"],
                        "topology_features": list(fam["variants"][vid]["topology_features"]),
                        "default_params": default_params(fid, vid),
                    }
                    for vid in fam["variant_order"]
                ],
            }
        )
    return out


def _require_family(family: str) -> dict[str, Any]:
    if family not in FAMILIES:
        raise ValueError(f"unknown family {family!r}; allowed: {list(FAMILY_ORDER)}")
    return FAMILIES[family]


def variant_ids(family: str) -> tuple[str, ...]:
    return tuple(_require_family(family)["variant_order"])


def _require_variant(family: str, variant_id: str) -> dict[str, Any]:
    fam = _require_family(family)
    if variant_id not in fam["variants"]:
        raise ValueError(
            f"unknown variant_id {variant_id!r} for family {family!r}; allowed: {list(fam['variant_order'])}"
        )
    return fam["variants"][variant_id]


def default_params(family: str, variant_id: str) -> dict[str, float]:
    fam = _require_family(family)
    var = _require_variant(family, variant_id)
    out = {k: float(v) for k, v in fam["base_params"].items()}
    out.update({k: float(v) for k, v in var["extra_params"].items()})
    return out


def allowed_params(family: str, variant_id: str) -> set[str]:
    return set(default_params(family, variant_id).keys())


def variant_script(family: str, variant_id: str) -> str:
    return str(_require_variant(family, variant_id)["script"])


def make_part_spec(family: str, params: Mapping[str, Any]) -> dict[str, Any]:
    """Minimal PartSpec-shaped dict for the advisor (declared wall/hole/fillet params)."""
    fam = _require_family(family)
    parameters = []
    for name in sorted(default_params(family, next(iter(fam["variant_order"]))).keys() | set(params.keys())):
        if name not in params:
            continue
        val = params[name]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            continue
        parameters.append({"name": name, "value": float(val), "unit": "mm"})
    return {
        "schema_version": "1.0",
        "part_type": fam["part_type"],
        "parameters": parameters,
    }


def validate_params(family: str, variant_id: str, params: Mapping[str, Any]) -> list[str]:
    """Deterministic numeric + semantic validation. Returns human-readable error strings."""
    fam = _require_family(family)
    _require_variant(family, variant_id)
    allowed = allowed_params(family, variant_id)
    bounds: dict[str, tuple[float, float]] = fam["bounds"]
    errors: list[str] = []
    clean: dict[str, float] = {}

    if not isinstance(params, Mapping):
        return ["params 必须是对象 {name: number}"]
    extra = sorted(set(params.keys()) - allowed)
    if extra:
        errors.append(f"未知/不适用于方案 {variant_id} 的参数：{extra}（可用参数：{sorted(allowed)}）")
    for name in sorted(allowed):
        if name not in params:
            errors.append(f"缺少参数 {name}")
            continue
        val = params[name]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
            errors.append(f"参数 {name} 必须是有限数值，收到 {val!r}")
            continue
        fv = float(val)
        lo, hi = bounds[name]
        if fv < lo or fv > hi:
            errors.append(f"参数 {name}={fv:g} 超出允许范围 [{lo:g}, {hi:g}]")
        clean[name] = fv
    if errors:
        return errors

    if family == "mounting_plate":
        L, W, T = clean["length"], clean["width"], clean["thickness"]
        d, inset, r = clean["hole_d"], clean["hole_inset"], clean["corner_r"]
        if inset - d / 2.0 < 0.5:
            errors.append(
                f"孔越界/贴边：hole_inset={inset:g} − hole_d/2={d / 2.0:g} = {inset - d / 2.0:g} < 0.5 mm 最小边距"
            )
        if min(L, W) - 2.0 * inset < d + 1.0:
            errors.append(
                f"孔位重叠/越界：min(length,width)−2×hole_inset={min(L, W) - 2.0 * inset:g} 小于 hole_d+1={d + 1.0:g}"
            )
        if 2.0 * r > min(L, W) - 0.5:
            errors.append(f"圆角过大：2×corner_r={2.0 * r:g} 超过 min(length,width)−0.5={min(L, W) - 0.5:g}")
        if T <= 0:
            errors.append(f"壁厚/板厚必须为正：thickness={T:g}")
        if variant_id == "lightweight_pocket":
            rib, pr = clean["pocket_rib"], clean["pocket_corner_r"]
            pw = L - 2.0 * (inset + d / 2.0 + rib)
            ph = W - 2.0 * (inset + d / 2.0 + rib)
            if pw < 4.0 or ph < 4.0:
                errors.append(
                    f"减重槽无效/过小：pocket={pw:g}×{ph:g} mm（需 ≥4×4 mm；请减小 hole_d/hole_inset 或 pocket_rib）"
                )
            elif pr > 0 and 2.0 * pr > min(pw, ph) - 0.2:
                errors.append(f"减重槽圆角过大：2×pocket_corner_r={2.0 * pr:g} 超过 min(pocket_w,pocket_h)−0.2={min(pw, ph) - 0.2:g}")
        if variant_id == "stiffened_boss":
            bd, bh = clean["boss_d"], clean["boss_height"]
            if bd - d < 1.0:
                errors.append(f"凸台壁厚为负/过薄：boss_d={bd:g} 必须 ≥ hole_d+1={d + 1.0:g}")
            if inset - bd / 2.0 < 0.5:
                errors.append(f"凸台超出板边：hole_inset={inset:g} − boss_d/2={bd / 2.0:g} < 0.5 mm")
            if min(L, W) - 2.0 * inset < bd + 1.0:
                errors.append(f"凸台重叠：min(length,width)−2×hole_inset={min(L, W) - 2.0 * inset:g} 小于 boss_d+1={bd + 1.0:g}")
            if bh < 0:
                errors.append(f"凸台高度不能为负：boss_height={bh:g}")
    elif family == "l_bracket":
        L, W, T = clean["length"], clean["base_width"], clean["base_thickness"]
        H, P = clean["total_height"], clean["plate_thickness"]
        d = clean["hole_d"]
        x1, x2, y, uz = clean["hole_x1"], clean["hole_x2"], clean["hole_y"], clean["upper_hole_z"]
        if P >= W - 0.5:
            errors.append(f"立板厚度 plate_thickness={P:g} 必须小于底板宽度 base_width−0.5={W - 0.5:g}")
        if T >= H - 0.5:
            errors.append(f"底板厚度 base_thickness={T:g} 必须小于总高 total_height−0.5={H - 0.5:g}")
        if y - d / 2.0 < 0.5 or y + d / 2.0 > W - 0.5:
            errors.append(f"底板孔越界：hole_y={y:g}、hole_d={d:g} 超出底板宽度 {W:g}")
        for nm, xv in (("hole_x1", x1), ("hole_x2", x2)):
            if xv - d / 2.0 < 0.5 or xv + d / 2.0 > L - 0.5:
                errors.append(f"{nm}={xv:g} 越界：孔边超出长度 {L:g}（需 0.5 ≤ x±hole_d/2 ≤ L−0.5）")
        if abs(x2 - x1) < d + 1.0:
            errors.append(f"底板两孔重叠：|hole_x2−hole_x1|={abs(x2 - x1):g} 小于 hole_d+1={d + 1.0:g}")
        if uz - d / 2.0 < 0.5 or uz + d / 2.0 > H - 0.5:
            errors.append(f"立板上孔越界：upper_hole_z={uz:g}、hole_d={d:g} 超出总高 {H:g}")
        if variant_id == "l_bracket_gusset":
            gt, leg = clean["gusset_thickness"], clean["gusset_leg"]
            if gt <= 0 or leg <= 0:
                errors.append(f"加强筋尺寸无效：gusset_thickness={gt:g}、gusset_leg={leg:g} 必须为正")
            if P + leg > W + 1e-9:
                errors.append(f"加强筋超出底板：plate_thickness+leg={P + leg:g} > base_width={W:g}")
            if T + leg > H + 1e-9:
                errors.append(f"加强筋超出总高：base_thickness+leg={T + leg:g} > total_height={H:g}")
            left, right = L / 2.0 - gt / 2.0, L / 2.0 + gt / 2.0
            lo_x, hi_x = min(x1, x2), max(x1, x2)
            if left < lo_x + d / 2.0 + 0.5 or right > hi_x - d / 2.0 - 0.5:
                errors.append(
                    f"加强筋与底板孔干涉/超出两孔之间：gusset x=[{left:g}, {right:g}]，孔 x=[{lo_x - d / 2:g}, {hi_x + d / 2:g}] 外缘"
                )
    if not errors:
        # numeric sanity on key structural dims (wall negative etc.)
        for name in sorted(allowed):
            if "thickness" in name and clean[name] <= 0:
                errors.append(f"{name} 必须 > 0（收到 {clean[name]:g}）")
    return errors


# ---------------------------------------------------------------------------
# 确定性改参解析（零 LLM）
# ---------------------------------------------------------------------------
class ParamEditError(ValueError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        clause: str | None = None,
        errors: Sequence[dict[str, Any]] | None = None,
        supported_params: Sequence[str] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.clause = clause
        self.errors = list(errors or [])
        self.supported_params = list(supported_params or [])

    def to_error(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "clause": self.clause,
            "errors": self.errors,
            "supported_params": self.supported_params,
        }


_FULLWIDTH_MAP = str.maketrans(
    {
        "０": "0",
        "１": "1",
        "２": "2",
        "３": "3",
        "４": "4",
        "５": "5",
        "６": "6",
        "７": "7",
        "８": "8",
        "９": "9",
        "．": ".",
        "＝": "=",
        "：": ":",
        "，": ",",
        "；": ";",
        "－": "-",
        "＋": "+",
        "　": " ",
    }
)

_CLAUSE_SPLIT_RE = re.compile(r"[,;。\n、]+")
_PREFIX_CN_RE = re.compile(r"^(?:请|麻烦|帮我|给我|帮忙|把|将|我的|我希望|我想要|让)+")
_SUFFIX_RE = re.compile(r"(?:吧|吗|啊|谢谢|即可)+$")
_PREFIX_EN_RE = re.compile(r"^(?:please\s+)?(?:set|change|update|edit|make)\s+", re.IGNORECASE)
_SEP_RE = re.compile(r"^(?:改成|改为|设为|设成|调成|调到|变成|改到|调整为|设置为|到|改|是|为|=|:|to(?=\s|$))\s*", re.IGNORECASE)
_NUMBER_RE = re.compile(r"^([-+]?\d+(?:\.\d+)?)\s*(?:mm|毫米)?$", re.IGNORECASE)


def _alias_index(family: str) -> list[tuple[str, str]]:
    """Return [(alias_lower, target_param)] sorted longest-alias-first."""
    fam = _require_family(family)
    idx: dict[str, str] = {}
    # Chinese (and explicit) aliases
    for alias, target in fam["aliases"].items():
        idx[alias.lower()] = target
    # English parameter names map to themselves (all family params, incl. variant extras)
    all_params: set[str] = set(fam["base_params"].keys())
    for v in fam["variants"].values():
        all_params |= set(v["extra_params"].keys())
    for p in all_params:
        idx.setdefault(p.lower(), p)
    return sorted(idx.items(), key=lambda kv: (-len(kv[0]), kv[0]))


def _match_alias(clause: str, aliases: Sequence[tuple[str, str]]) -> tuple[str, str] | None:
    low = clause.lower()
    for alias, target in aliases:
        if not low.startswith(alias):
            continue
        # ASCII-ending alias needs a word boundary so e.g. "hole" doesn't match "holes"
        if alias and alias[-1].isascii() and (alias[-1].isalnum() or alias[-1] == "_"):
            nxt = low[len(alias) : len(alias) + 1]
            if nxt and (nxt.isascii() and (nxt.isalnum() or nxt == "_")):
                continue
        return alias, target
    return None


def parse_param_edit(text: str, *, family: str, variant_id: str) -> dict[str, float]:
    """Parse a deterministic CN/EN parameter edit instruction into {param: value}.

    Supported shapes (comma/semicolon/、/newline separated for multiple edits):
      「把孔径改成 8」「厚度改 10」「长度 120」「孔径改为8毫米」「hole_d=8」
      「hole_d: 8」「set hole_d to 8」「change thickness to 10」
    Unknown words, non-numeric values, ambiguous aliases or params that do not
    belong to this variant raise ``ParamEditError`` — never guessed.
    """
    if not isinstance(text, str) or not text.strip():
        raise ParamEditError("EMPTY_EDIT_TEXT", "改参指令为空；请给出如「把孔径改成 8」或「hole_d=8」", supported_params=sorted(allowed_params(family, variant_id)))
    allowed = allowed_params(family, variant_id)
    aliases = _alias_index(family)
    norm = text.translate(_FULLWIDTH_MAP).strip()
    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(norm) if c.strip()]
    if not clauses:
        raise ParamEditError("EMPTY_EDIT_TEXT", "改参指令为空；请给出如「把孔径改成 8」或「hole_d=8」", supported_params=sorted(allowed))

    edits: dict[str, float] = {}
    errors: list[dict[str, Any]] = []
    for raw in clauses:
        clause = raw.strip().strip(" \t!！?？").strip()
        clause = _PREFIX_CN_RE.sub("", clause).strip()
        clause = _PREFIX_EN_RE.sub("", clause).strip()
        clause = _SUFFIX_RE.sub("", clause).strip()
        matched = _match_alias(clause, aliases)
        if matched is None:
            errors.append({"clause": raw, "code": "UNRECOGNIZED_TERM", "message": f"无法识别的参数/指令：{raw!r}"})
            continue
        alias, target = matched
        if target not in allowed:
            errors.append(
                {
                    "clause": raw,
                    "code": "PARAM_NOT_APPLICABLE",
                    "message": f"参数 {target}（来自 {alias!r}）不属于方案 {variant_id}；可用参数：{sorted(allowed)}",
                }
            )
            continue
        rest = clause[len(alias) :].strip()
        rest = _SEP_RE.sub("", rest).strip()
        m = _NUMBER_RE.match(rest)
        if not m:
            # allow trailing unit words with space e.g. "8 mm" already handled; otherwise honest error
            errors.append(
                {
                    "clause": raw,
                    "code": "UNRECOGNIZED_VALUE",
                    "message": f"参数 {target} 的值无法解析为数字：{rest!r}（子句 {raw!r}）；不会猜测数值",
                }
            )
            continue
        val = float(m.group(1))
        if not math.isfinite(val):
            errors.append({"clause": raw, "code": "UNRECOGNIZED_VALUE", "message": f"参数 {target} 的值非有限数：{raw!r}"})
            continue
        edits[target] = val

    if errors:
        code = "UNRECOGNIZED_EDIT" if any(e["code"] in ("UNRECOGNIZED_TERM", "UNRECOGNIZED_VALUE") for e in errors) else "PARAM_NOT_APPLICABLE"
        first = errors[0]["message"]
        raise ParamEditError(
            code,
            f"改参指令存在无法识别/不适用的部分，未应用任何修改：{first}",
            clause=errors[0].get("clause"),
            errors=errors,
            supported_params=sorted(allowed),
        )
    if not edits:
        raise ParamEditError("EMPTY_EDIT_TEXT", "未能从指令中解析出任何参数修改", supported_params=sorted(allowed))
    return edits


# ---------------------------------------------------------------------------
# 透明打分：权重档案 + 逐项公式 + unavailable 排除
# ---------------------------------------------------------------------------
WEIGHT_PROFILES: dict[str, dict[str, float]] = {
    "balanced": {
        "geometry_validity": 0.13,
        "mass_g": 0.20,
        "cnc_envelope": 0.13,
        "cnc_deep_hole_ratio": 0.11,
        "cnc_internal_corner_fillet": 0.10,
        "cnc_multi_setup": 0.08,
        "fdm_build_volume": 0.13,
        "fdm_wall_thickness": 0.11,
        "fdm_overhang_support": 0.10,
        "fdm_small_holes": 0.08,
        "fea_stress": 0.15,
        "interference_check": 0.05,
        "cost_estimate": 0.05,
        "center_of_mass": 0.0,
        "bounding_box": 0.0,
    },
    "lightweight": {
        "geometry_validity": 0.10,
        "mass_g": 0.55,
        "cnc_envelope": 0.04,
        "cnc_deep_hole_ratio": 0.03,
        "cnc_internal_corner_fillet": 0.02,
        "cnc_multi_setup": 0.01,
        "fdm_build_volume": 0.04,
        "fdm_wall_thickness": 0.03,
        "fdm_overhang_support": 0.02,
        "fdm_small_holes": 0.01,
        "fea_stress": 0.15,
        "interference_check": 0.05,
        "cost_estimate": 0.05,
        "center_of_mass": 0.0,
        "bounding_box": 0.0,
    },
    "cnc_friendly": {
        "geometry_validity": 0.12,
        "mass_g": 0.08,
        "cnc_envelope": 0.15,
        "cnc_deep_hole_ratio": 0.16,
        "cnc_internal_corner_fillet": 0.14,
        "cnc_multi_setup": 0.10,
        "fdm_build_volume": 0.10,
        "fdm_wall_thickness": 0.08,
        "fdm_overhang_support": 0.05,
        "fdm_small_holes": 0.05,
        "fea_stress": 0.15,
        "interference_check": 0.05,
        "cost_estimate": 0.05,
        "center_of_mass": 0.0,
        "bounding_box": 0.0,
    },
    "print_friendly": {
        "geometry_validity": 0.12,
        "mass_g": 0.13,
        "fdm_build_volume": 0.15,
        "fdm_wall_thickness": 0.15,
        "fdm_overhang_support": 0.12,
        "fdm_small_holes": 0.08,
        "cnc_envelope": 0.10,
        "cnc_deep_hole_ratio": 0.05,
        "cnc_internal_corner_fillet": 0.05,
        "cnc_multi_setup": 0.05,
        "fea_stress": 0.15,
        "interference_check": 0.05,
        "cost_estimate": 0.05,
        "center_of_mass": 0.0,
        "bounding_box": 0.0,
    },
}

SCORING_RUBRIC: dict[str, dict[str, str]] = {
    "geometry_validity": {
        "title": "几何有效性 / 水密性",
        "category": "几何完整性",
        "formula": "advisor status == 'pass' → 100；warn → 0",
        "assumption": "B-rep solid.is_valid + shell.is_manifold + STL mesh 水密（OCCT/trimesh 确定性检查）",
    },
    "mass_g": {
        "title": "质量效率（材料利用率 / 相对实心毛坯的体积节省）",
        "category": "质量效率",
        "formula": (
            f"saved = 1 − volume_mm3 / nominal_solid_volume_mm3；"
            f"score = 100 × clamp01(saved / {MASS_SAVING_FULL_SCORE_FRACTION:g})"
        ),
        "assumption": (
            "名义实心体积：安装板 = length×width×thickness；L 支架 = 底板∪立板（L×W×T + L×P×H − L×P×T，无孔无筋）；"
            f"满分锚点 {MASS_SAVING_FULL_SCORE_FRACTION:.0%} 为显式假设；仅衡量体积/材料节省，不含 FEA 强度校核（fea_stress unavailable）"
        ),
    },
    "center_of_mass": {
        "title": "质心（Center of Mass）",
        "category": "信息项",
        "formula": "权重 0：仅展示真实质心数值，不参与总分",
        "assumption": "质心是中性实测信息（取决于坐标系），无绝对优劣",
    },
    "bounding_box": {
        "title": "包络尺寸与表面积",
        "category": "信息项",
        "formula": "权重 0：仅展示真实包络/表面积，不参与总分",
        "assumption": "包络/装夹适配由工艺项（cnc_envelope / fdm_build_volume）单独计分",
    },
    "cnc_envelope": {
        "title": "CNC 包络 / 毛坯尺寸检查",
        "category": "包络/装夹工艺性",
        "formula": "status == 'pass' → 100；warn（超出小型三轴参考行程）→ 30",
        "assumption": "参考行程 500×400×200 mm、毛坯每边余量 5 mm（advisor 显式假设）",
    },
    "cnc_deep_hole_ratio": {
        "title": "CNC 深孔径比检查",
        "category": "深孔工艺性",
        "formula": "无孔 → 100；ratio ≤ 1 → 100；1 < ratio ≤ limit → 100×(limit−ratio)/(limit−1)；ratio > limit → max(0, 40×(1−(ratio−limit)/limit))",
        "assumption": f"limit = {CNC_DEEP_HOLE_RATIO:g}（advisor 显式经验阈值）；ratio = 实测孔深 / 孔径",
    },
    "cnc_internal_corner_fillet": {
        "title": "CNC 内角圆角 / 刀具半径提醒",
        "category": "圆角/刀具工艺性",
        "formula": f"status == 'info' 且实测圆角 → 100×clamp01(min_fillet_radius / {FILLET_FULL_SCORE_RADIUS_MM:g})；warn（未检测到圆角）→ 30",
        "assumption": f"满分锚点 R{FILLET_FULL_SCORE_RADIUS_MM:g}（Ø6 立铣刀半径）为显式假设；B-rep 实测最小圆角半径",
    },
    "cnc_multi_setup": {
        "title": "CNC 多面装夹提示",
        "category": "包络/装夹工艺性",
        "formula": "status == 'pass'（单轴一次装夹）→ 100；warn → 100 / 加工方向数",
        "assumption": "按实测孔/凸台轴向统计，每个非平行轴向至少一次装夹（3 轴 CNC）",
    },
    "fdm_build_volume": {
        "title": "FDM 成型空间检查（打印床包络）",
        "category": "打印包络/工艺性",
        "formula": "status == 'pass' → 100；warn 且旋转可放入 → 50；warn 放不下 → 0",
        "assumption": "参考打印床 220×220×250 mm（advisor 显式假设，未计边距/裙边）",
    },
    "fdm_wall_thickness": {
        "title": "FDM 薄壁 / 细特征检查",
        "category": "壁厚工艺性",
        "formula": f"score = 100 × clamp01(min_wall_mm / {FDM_RECOMMENDED_WALL_MM:g})",
        "assumption": f"满分锚点 {FDM_RECOMMENDED_WALL_MM:g} mm（3 圈 × 0.4 mm 线宽，advisor 显式假设）",
    },
    "fdm_overhang_support": {
        "title": "FDM 悬垂 / 支撑风险",
        "category": "悬垂工艺性",
        "formula": f"score = 100 × clamp01(1 − overhang_area_fraction / {FDM_OVERHANG_FULL_PENALTY_FRACTION:g})",
        "assumption": f"悬垂面积占表面积 {FDM_OVERHANG_FULL_PENALTY_FRACTION:.0%} 即 0 分（显式假设）；trimesh 面法向实测，假设 +Z 为打印方向",
    },
    "fdm_small_holes": {
        "title": "FDM 小孔缩孔提示",
        "category": "小孔工艺性",
        "formula": f"score = 100 × clamp01(min_hole_mm / {FDM_SMALL_HOLE_MM:g})",
        "assumption": f"满分锚点 Ø{FDM_SMALL_HOLE_MM:g} mm（advisor 小孔缩孔提示阈值）",
    },
    "fea_stress": {
        "title": "应力/变形 FEA 分析",
        "category": "未实现项（unavailable）",
        "formula": "status == 'unavailable' → 从分母排除、归一化剩余权重，绝不按 0 分计",
        "assumption": "待后续阶段接入真实 FEA 求解器；不宣称任何刚度/强度排名",
    },
    "interference_check": {
        "title": "装配干涉检查",
        "category": "未实现项（unavailable）",
        "formula": "status == 'unavailable' → 从分母排除、归一化剩余权重，绝不按 0 分计",
        "assumption": "待后续阶段接入真实装配/干涉数据源",
    },
    "cost_estimate": {
        "title": "成本/工时报价估算",
        "category": "未实现项（unavailable）",
        "formula": "status == 'unavailable' → 从分母排除、归一化剩余权重，绝不按 0 分计",
        "assumption": "待后续阶段接入真实报价数据源",
    },
}


def _clamp01(x: float) -> float:
    return 0.0 if x < 0.0 else 1.0 if x > 1.0 else x


def nominal_solid_volume_mm3(family: str, params: Mapping[str, Any]) -> float | None:
    """Nominal solid (no holes / pocket / boss / gusset) reference volume from the params."""
    try:
        if family == "mounting_plate":
            return float(params["length"]) * float(params["width"]) * float(params["thickness"])
        if family == "l_bracket":
            L = float(params["length"])
            W = float(params["base_width"])
            T = float(params["base_thickness"])
            H = float(params["total_height"])
            P = float(params["plate_thickness"])
            return L * W * T + L * P * H - L * P * T
    except (KeyError, TypeError, ValueError):
        return None
    return None


def _score_item(
    item: Mapping[str, Any],
    *,
    family: str | None,
    params: Mapping[str, Any] | None,
    geometry: Mapping[str, Any],
) -> tuple[float | None, str, dict[str, Any]]:
    """Return (score_0_100_or_None, formula_applied, details)."""
    iid = str(item["id"])
    status = str(item.get("status"))
    value = item.get("value")
    details = item.get("details") if isinstance(item.get("details"), Mapping) else {}
    rubric = SCORING_RUBRIC.get(iid, {})
    formula = rubric.get("formula", "未定义评分公式（按信息项处理，不计分）")

    if iid == "geometry_validity":
        s = 100.0 if status == "pass" else 0.0
        return s, formula, {"advisor_status": status}
    if iid == "mass_g":
        vol = geometry.get("volume_mm3")
        nominal = nominal_solid_volume_mm3(family, params or {}) if family else None
        if vol is None or nominal is None or nominal <= 0:
            return None, formula, {"reason": "缺少真实体积或名义实心体积，无法计算材料利用率"}
        saved = 1.0 - float(vol) / float(nominal)
        s = 100.0 * _clamp01(saved / MASS_SAVING_FULL_SCORE_FRACTION)
        return s, formula, {
            "volume_mm3": round(float(vol), 4),
            "nominal_solid_volume_mm3": round(float(nominal), 4),
            "saved_fraction": round(saved, 6),
            "full_score_anchor_fraction": MASS_SAVING_FULL_SCORE_FRACTION,
        }
    if iid == "cnc_envelope":
        s = 100.0 if status == "pass" else 30.0
        return s, formula, {"advisor_status": status}
    if iid == "fdm_build_volume":
        if status == "pass":
            s = 100.0
        else:
            s = 50.0 if bool(details.get("fits_when_reoriented")) else 0.0
        return s, formula, {"advisor_status": status, "fits_when_reoriented": details.get("fits_when_reoriented")}
    if iid == "cnc_deep_hole_ratio":
        if value is None:
            return 100.0, formula, {"reason": "无孔特征（advisor pass），深孔分项满分"}
        ratio = float(value)
        limit = float(details.get("threshold") or CNC_DEEP_HOLE_RATIO)
        if ratio <= 1.0:
            s = 100.0
        elif ratio <= limit:
            s = 100.0 * (limit - ratio) / (limit - 1.0) if limit > 1.0 else 100.0
        else:
            s = max(0.0, 40.0 * (1.0 - (ratio - limit) / limit))
        return s, formula, {"ratio": round(ratio, 4), "limit": limit}
    if iid == "cnc_internal_corner_fillet":
        if status == "warn":
            return 30.0, formula, {"advisor_status": status, "reason": "未检测到圆角（尖内角需清角）"}
        if value is None:
            return None, formula, {"reason": "无圆角实测值"}
        rmin = float(value)
        s = 100.0 * _clamp01(rmin / FILLET_FULL_SCORE_RADIUS_MM)
        return s, formula, {"min_fillet_radius_mm": round(rmin, 4), "full_score_anchor_mm": FILLET_FULL_SCORE_RADIUS_MM}
    if iid == "cnc_multi_setup":
        if status == "pass":
            return 100.0, formula, {"axis_count": 1}
        n = details.get("axis_count")
        if not isinstance(n, (int, float)) and isinstance(value, (list, tuple)):
            n = len(value)
        n = int(n) if isinstance(n, (int, float)) and n > 0 else 2
        return 100.0 / float(n), formula, {"axis_count": n}
    if iid == "fdm_wall_thickness":
        if value is None:
            return None, formula, {"reason": "缺少壁厚实测/声明值"}
        t = float(value)
        s = 100.0 * _clamp01(t / FDM_RECOMMENDED_WALL_MM)
        return s, formula, {"min_wall_mm": round(t, 4), "full_score_anchor_mm": FDM_RECOMMENDED_WALL_MM}
    if iid == "fdm_overhang_support":
        frac = details.get("overhang_area_fraction")
        if frac is None:
            total = details.get("total_area_mm2")
            area = details.get("overhang_area_mm2", value)
            if total and area is not None and float(total) > 0:
                frac = float(area) / float(total)
            else:
                return None, formula, {"reason": "缺少悬垂面积占比"}
        frac = float(frac)
        s = 100.0 * (1.0 - _clamp01(frac / FDM_OVERHANG_FULL_PENALTY_FRACTION))
        return s, formula, {"overhang_area_fraction": round(frac, 6), "full_penalty_fraction": FDM_OVERHANG_FULL_PENALTY_FRACTION}
    if iid == "fdm_small_holes":
        if value is None:
            return None, formula, {"reason": "缺少孔径实测/声明值"}
        d = float(value)
        s = 100.0 * _clamp01(d / FDM_SMALL_HOLE_MM)
        return s, formula, {"min_hole_mm": round(d, 4), "full_score_anchor_mm": FDM_SMALL_HOLE_MM}
    return None, formula, {"reason": "该 id 未在评分规则中定义（按信息项处理，不计分）"}


def score_advisor_report(
    report: Mapping[str, Any],
    *,
    goal: str = "balanced",
    family: str | None = None,
    params: Mapping[str, Any] | None = None,
    profile_override: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """Turn a real ``analyze()`` report into a transparent, honest scoring table.

    Honesty rules:
      * ``status == "unavailable"`` items are NEVER scored 0; they are removed
        from the denominator, remaining configured weights are re-normalised to
        sum to 1, and they are listed in ``excluded_unavailable_items``.
      * Weight-0 info items (center_of_mass, bounding_box) are shown but not scored.
      * ``coverage_ratio`` reports available/total items (and the breakdown).
    """
    if goal not in WEIGHT_PROFILES:
        raise ValueError(f"unknown goal {goal!r}; allowed: {list(GOAL_IDS)}")
    prof = dict(profile_override) if profile_override is not None else dict(WEIGHT_PROFILES[goal])
    items = report.get("items") or {}
    if not isinstance(items, Mapping):
        raise ValueError("report['items'] must be a mapping")
    geometry = report.get("geometry") if isinstance(report.get("geometry"), Mapping) else {}
    process = report.get("process") if isinstance(report.get("process"), Mapping) else {}
    material = report.get("material") if isinstance(report.get("material"), Mapping) else {}

    rows: list[dict[str, Any]] = []
    for iid, item in items.items():
        if not isinstance(item, Mapping):
            continue
        status = str(item.get("status"))
        configured = float(prof.get(iid, 0.0))
        rubric = SCORING_RUBRIC.get(iid, {})
        row: dict[str, Any] = {
            "id": iid,
            "title": str(item.get("title") or rubric.get("title") or iid),
            "category": rubric.get("category", "未分类"),
            "advisor_status": status,
            "advisor_value": item.get("value"),
            "unit": item.get("unit"),
            "advisor_message": item.get("message", ""),
            "weight_configured": round(configured, 6),
            "weight_effective": 0.0,
            "included_in_denominator": False,
            "score": None,
            "weighted_points": 0.0,
            "formula": rubric.get("formula", ""),
            "assumption": rubric.get("assumption", ""),
            "details": {},
            "reason": "",
        }
        if status == "unavailable":
            row["reason"] = "advisor status=unavailable：已从分母排除、不计 0 分（剩余有效权重归一化）"
            row["formula"] = "status == 'unavailable' → 排除出分母（不按 0 分计）"
        elif configured <= 0.0:
            row["reason"] = "信息项（weight_configured=0）：仅展示真实实测值，不参与总分"
        else:
            score, formula, extra = _score_item(item, family=family, params=params, geometry=geometry)
            if score is None:
                row["reason"] = str(extra.get("reason") or "缺少评分所需数据，未计入分母")
                row["details"] = extra
            else:
                row["score"] = round(float(score), 2)
                row["included_in_denominator"] = True
                row["weighted_points"] = float(score) * configured  # replaced after normalization
                row["formula"] = formula
                row["details"] = extra
        rows.append(row)

    raw_scored = sum(r["weight_configured"] for r in rows if r["included_in_denominator"])
    raw_unavail = sum(r["weight_configured"] for r in rows if r["advisor_status"] == "unavailable")
    raw_info = sum(
        r["weight_configured"]
        for r in rows
        if r["advisor_status"] != "unavailable" and r["weight_configured"] <= 0.0
    )
    unscored_available = [
        r["id"] for r in rows if r["advisor_status"] != "unavailable" and r["weight_configured"] > 0.0 and not r["included_in_denominator"]
    ]

    total = 0.0
    for r in rows:
        if r["included_in_denominator"] and raw_scored > 0:
            eff = r["weight_configured"] / raw_scored
            r["weight_effective"] = round(eff, 8)
            r["weighted_points"] = round(float(r["score"]) * eff, 4)
            total += float(r["score"]) * eff
    effective_sum = sum(r["weight_effective"] for r in rows if r["included_in_denominator"])
    total_score = round(total, 2) if raw_scored > 0 else None

    excluded_unavailable = [
        {
            "id": r["id"],
            "title": r["title"],
            "advisor_status": "unavailable",
            "configured_weight": r["weight_configured"],
            "message": r["advisor_message"],
            "policy": "不计 0 分、不计入分母；剩余有效权重已归一化",
        }
        for r in rows
        if r["advisor_status"] == "unavailable"
    ]
    info_items = [
        {"id": r["id"], "title": r["title"], "advisor_status": r["advisor_status"], "value": r["advisor_value"], "unit": r["unit"]}
        for r in rows
        if r["advisor_status"] != "unavailable" and r["weight_configured"] <= 0.0
    ]

    n_total = len(rows)
    n_avail = sum(1 for r in rows if r["advisor_status"] != "unavailable")
    n_scored = sum(1 for r in rows if r["included_in_denominator"])
    n_info = len(info_items)
    n_unavail = len(excluded_unavailable)
    ratio = round(n_avail / n_total, 4) if n_total else None
    label = (
        f"有效评分覆盖率 {n_avail}/{n_total} 项"
        f"（其中 {n_scored} 项计分、{n_info} 项信息项仅展示；"
        f"{n_unavail} 项 unavailable 已从分母排除，不计 0 分）"
    )

    return {
        "schema_version": "1.0",
        "module": "transparent_scoring",
        "goal": goal,
        "goal_label": GOAL_LABELS.get(goal, goal),
        "material_id": material.get("id"),
        "process": {"requested": process.get("requested"), "resolved": process.get("resolved"), "basis": process.get("basis")},
        "weights_profile": {k: round(float(v), 6) for k, v in prof.items()},
        "items": rows,
        "excluded_unavailable_items": excluded_unavailable,
        "info_items": info_items,
        "unscored_available_weighted_items": unscored_available,
        "weight_normalization": {
            "raw_weight_sum_scored_available": round(raw_scored, 6),
            "raw_weight_sum_unavailable_excluded": round(raw_unavail, 6),
            "raw_weight_sum_info_only_zero": round(raw_info, 6),
            "normalized_effective_weight_sum": round(effective_sum, 6),
            "note": (
                "分母只含「advisor 可用且权重>0」的项：unavailable 项的配置权重整数排除、"
                "剩余有效权重归一化到 1；信息项权重为 0 不参与"
            ),
        },
        "coverage_ratio": {
            "available_items": n_avail,
            "total_items": n_total,
            "unavailable_excluded": n_unavail,
            "scoreable_items": n_scored,
            "info_only_items": n_info,
            "ratio": ratio,
            "label": label,
        },
        "total_score": total_score,
        "total_score_formula": "total_score = Σ(score_i × weight_effective_i) over included_in_denominator items; weight_effective_i = weight_configured_i / Σ(weight_configured over included)",
        "honesty_note": (
            "status=unavailable 的项（如 fea_stress/interference_check/cost_estimate，以及无 STL 时的悬垂等）"
            "绝不计 0 分、不进分母；各分项分数、权重与公式全部摊开可复算。评分只反映可验证几何/工艺项，"
            "不代表刚度/强度或成本优劣。"
        ),
    }


__all__ = [
    "FAMILIES",
    "FAMILY_ORDER",
    "FDM_OVERHANG_FULL_PENALTY_FRACTION",
    "FILLET_FULL_SCORE_RADIUS_MM",
    "GOAL_IDS",
    "GOAL_LABELS",
    "MASS_SAVING_FULL_SCORE_FRACTION",
    "ParamEditError",
    "SCORING_RUBRIC",
    "WEIGHT_PROFILES",
    "allowed_params",
    "default_params",
    "list_families",
    "make_part_spec",
    "nominal_solid_volume_mm3",
    "parse_param_edit",
    "score_advisor_report",
    "validate_params",
    "variant_ids",
    "variant_script",
]
