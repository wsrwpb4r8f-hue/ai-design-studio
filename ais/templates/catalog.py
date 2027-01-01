"""常见机械零件参数化模板目录（纯元数据 + 参数校验，不依赖 build123d）。

选项 B 第三棒：按 brief 要求沉淀 10 个常见工业/创客零件的参数化模板。本模块只负责
「目录元数据 + 参数硬边界 + 跨参数几何合法性校验」；真实 build123d 建模与实测在
``ais.templates.builders``。

设计原则：
  * 每个参数写明 名称 / 类型 / 单位 / 默认值 / 硬边界 ``min``/``max`` / 说明；
  * 跨参数几何约束逐条有 ``id`` 与中文原因，校验失败返回结构化 issue 列表，
    **绝不静默修数、绝不把非法参数夹到边界内**；
  * 参数单位统一 mm 或 deg（角度），数值均为有限数；整数型参数（如翅片数）
    只接受整数值，非整数一律报错而不是四舍五入；
  * 本目录是**通用参数化模板**，与 ``tests/parts/P01..P10`` 这些一次性参考夹具
    不同：模板可任意合法改参、每次真建模并给出解析公式对照。

所有阈值/默认值属于工程常用初值，不构成标准件规格或设计许用值；实际以加工厂
能力与正式标准为准。
"""

from __future__ import annotations

import copy
import math
from typing import Any, Callable, Mapping

TEMPLATE_SCHEMA_VERSION = "1.0"
TEMPLATE_DISCLAIMER = (
    "通用参数化模板参考，默认值与边界为工程常用初值，不构成标准件规格或设计许用值；"
    "实际以加工厂能力、材料与正式标准为准。"
)

PROCESS_TAG_LABELS: dict[str, str] = {
    "fdm": "FDM 3D 打印",
    "cnc": "CNC 铣削加工",
    "sheet_metal": "钣金折弯",
    "turning": "车削（回转体）",
}


def _p(
    name: str,
    label: str,
    unit: str,
    default: float | int,
    min_v: float | int,
    max_v: float | int,
    description: str,
    *,
    kind: str = "number",
) -> dict[str, Any]:
    return {
        "name": name,
        "label": label,
        "unit": unit,
        "type": kind,  # "number" | "integer"
        "default": default,
        "min": min_v,
        "max": max_v,
        "description": description,
    }


# --------------------------------------------------------------------------- #
# 10 个模板的声明式元数据
# --------------------------------------------------------------------------- #
TEMPLATES: list[dict[str, Any]] = [
    {
        "id": "shaft_stepped",
        "name": "阶梯轴",
        "name_en": "Stepped Shaft",
        "category": "power_transmission",
        "summary": "三段同轴阶梯圆轴，两端可选 45° 倒角（回转体，轴沿 Z 自 z=0 起）。",
        "description": (
            "沿 Z 轴自下而上为 d1/l1、d2/l2、d3/l3 三段圆柱，直径逐段递减；"
            "两端外圆棱边可选 45° 等距倒角（chamfer=0 表示不倒角）。"
        ),
        "process_tags": ["turning", "cnc"],
        "parameters": [
            _p("d1", "大端直径", "mm", 20.0, 3.0, 200.0, "第一段（z=0 端）外径"),
            _p("l1", "大端长度", "mm", 30.0, 1.0, 500.0, "第一段长度"),
            _p("d2", "中段直径", "mm", 12.0, 2.0, 200.0, "第二段外径，必须小于 d1"),
            _p("l2", "中段长度", "mm", 40.0, 1.0, 500.0, "第二段长度"),
            _p("d3", "小端直径", "mm", 8.0, 1.0, 200.0, "第三段外径，必须小于 d2"),
            _p("l3", "小端长度", "mm", 20.0, 1.0, 500.0, "第三段长度"),
            _p("chamfer", "端部倒角", "mm", 1.0, 0.0, 10.0, "两端外圆 45° 等距倒角尺寸；0 = 不倒角"),
        ],
        "constraints": [
            {"id": "diameter_steps_descending", "expr": "d1 - d2 >= 0.5 且 d2 - d3 >= 0.5", "message": "阶梯轴需逐段变细：d1 > d2 > d3（每级至少相差 0.5 mm）"},
            {"id": "chamfer_fits_end_diameters", "expr": "chamfer <= min(d1, d3) / 4", "message": "倒角不能大于端部直径的 1/4，否则端面几乎被倒穿"},
            {"id": "chamfer_fits_lengths", "expr": "chamfer <= l1 且 chamfer <= l3", "message": "倒角长度不能超过对应端段长度"},
        ],
        "engineering_notes": [
            "直径变化处未做退刀槽/过渡圆角，真实车削可在台阶根部加 R0.2–0.5 或退刀槽（由加工厂按刀具确定）。",
            "支承轴颈建议与轴承内径同公差带（如 k6/h6），本模板只给名义几何，不含公差。",
            "长径比大于 20 时需评估车削抖动与顶尖支承。",
        ],
    },
    {
        "id": "bushing_flanged",
        "name": "带法兰衬套",
        "name_en": "Flanged Bushing",
        "category": "bearing_bushing",
        "summary": "一端带止口法兰的直套筒，通孔贯穿（轴沿 Z，法兰在 z=0 端）。",
        "description": (
            "法兰盘外径 flange_d、厚 flange_t；套筒外径 od、总长 length；"
            "内孔 bore_d 贯穿全长。法兰与套筒同轴，z=0 为法兰底面。"
        ),
        "process_tags": ["turning", "cnc"],
        "parameters": [
            _p("flange_d", "法兰外径", "mm", 26.0, 3.0, 300.0, "法兰盘外径，须大于套筒外径"),
            _p("flange_t", "法兰厚度", "mm", 3.0, 0.5, 50.0, "法兰轴向厚度，须小于总长"),
            _p("od", "套筒外径", "mm", 16.0, 2.0, 250.0, "套筒外径，须小于法兰外径"),
            _p("length", "总长", "mm", 20.0, 1.0, 400.0, "自法兰底面到套筒端面的总长"),
            _p("bore_d", "内孔直径", "mm", 10.0, 1.0, 200.0, "贯穿全长通孔直径"),
        ],
        "constraints": [
            {"id": "flange_larger_than_sleeve", "expr": "flange_d - od >= 1.0", "message": "法兰外径至少比套筒外径大 1.0 mm（单边止口 ≥0.5 mm）"},
            {"id": "sleeve_wall_min", "expr": "od - bore_d >= 1.0", "message": "套筒壁厚至少 0.5 mm（od - bore_d ≥ 1.0 mm）"},
            {"id": "flange_shorter_than_total", "expr": "length - flange_t >= 0.5", "message": "总长必须大于法兰厚度至少 0.5 mm，否则不是带法兰套筒"},
        ],
        "engineering_notes": [
            "滑动轴承衬套常用材料：黄铜 C360、锡青铜、PTFE 复合或工程塑料；压入座孔时外径需按过盈量配作。",
            "内孔可加工油槽/油孔，本模板为简化直孔。",
            "法兰与套筒过渡处未做圆角；承力时建议 R0.3–1.0 过渡。",
        ],
    },
    {
        "id": "spacer_standoff",
        "name": "六角隔离柱",
        "name_en": "Hex Standoff / Spacer",
        "category": "fastener_spacer",
        "summary": "六角棱柱隔离柱/垫套，中心通孔贯穿（轴线沿 Z，对边宽度 af）。",
        "description": (
            "正六边形截面（对边宽度 af）拉伸 length，中心贯穿圆孔 hole_d。"
            "六边形有一组对边平行于 X 轴：X 向包围盒 = 2·af/√3，Y 向 = af。"
        ),
        "process_tags": ["turning", "cnc", "fdm"],
        "parameters": [
            _p("af", "对边宽度", "mm", 6.0, 2.0, 80.0, "正六边形对边距离（AF，扳手公称尺寸）"),
            _p("length", "长度", "mm", 12.0, 1.0, 200.0, "隔离柱轴向长度"),
            _p("hole_d", "通孔直径", "mm", 3.2, 0.5, 70.0, "中心通孔直径（如 M3 过孔约 3.2–3.4）"),
        ],
        "constraints": [
            {"id": "hole_fits_hex", "expr": "af - hole_d >= 1.0", "message": "通孔直径至少比对边宽度小 1.0 mm（每侧壁厚 ≥0.5 mm）"},
        ],
        "engineering_notes": [
            "AF 6 mm 对应常见 M3 六角铜柱；AF 5.5 mm 为 M3 尼龙柱常见规格。",
            "隔离柱两端通常攻丝（M3/M2.5）而非通孔；本模板为通孔简化件，需要螺纹时在出图时标注。",
            "FDM 打印时小尺寸六角柱强度有限，建议加大 AF 或改圆套。",
        ],
    },
    {
        "id": "u_bracket",
        "name": "U 型安装支架",
        "name_en": "U Bracket",
        "category": "mounting_bracket",
        "summary": "等壁厚 U 形折弯/机加支架，两侧壁各两个通孔（开口朝 +Z，宽度沿 X）。",
        "description": (
            "底板厚 t 占 z∈[0,t]，左右两侧壁厚 t、外高 height，沿 Y 通长 depth；"
            "两侧壁各有两个沿 X 贯通的安装孔，孔心 y=hole_inset 与 depth-hole_inset，"
            "孔心高度 z=height/2。"
        ),
        "process_tags": ["sheet_metal", "cnc", "fdm"],
        "parameters": [
            _p("width", "外宽", "mm", 60.0, 10.0, 400.0, "U 形外部总宽（X）"),
            _p("depth", "深度", "mm", 40.0, 10.0, 400.0, "U 形沿 Y 的长度"),
            _p("height", "外高", "mm", 25.0, 5.0, 300.0, "侧壁总高（Z）"),
            _p("thickness", "壁厚", "mm", 3.0, 0.5, 30.0, "底板与侧壁的统一壁厚"),
            _p("hole_d", "侧壁通孔直径", "mm", 5.0, 0.5, 50.0, "两侧壁安装孔直径"),
            _p("hole_inset", "孔距端边", "mm", 8.0, 1.0, 200.0, "孔心距 Y 向前后两端的距离（两孔前后对称）"),
        ],
        "constraints": [
            {"id": "inner_gap_positive", "expr": "width - 2*thickness >= 1.0", "message": "两侧壁之间至少留 1.0 mm 净空（width > 2·thickness）"},
            {"id": "hole_clears_base", "expr": "height - thickness - hole_d >= 0.5", "message": "侧壁孔不得切入底板：height - thickness - hole_d ≥ 0.5 mm"},
            {"id": "holes_inside_depth", "expr": "hole_inset - hole_d/2 >= 0.5 且 depth - hole_inset - hole_d/2 >= 0.5", "message": "孔边距 Y 向前后端面至少 0.5 mm"},
            {"id": "holes_not_overlapping", "expr": "depth - 2*hole_inset >= hole_d + 1.0", "message": "两个侧壁孔之间至少留 1.0 mm 材料，不能相互贯通或重叠"},
        ],
        "engineering_notes": [
            "钣金折弯做此件时，两侧壁与底板之间的内圆角由板厚/模具决定，本模板按直角块体简化（未加内 R）；需要折弯展开请另算 K 因子。",
            "两侧壁孔同轴贯通，便于穿螺栓或销轴；孔径按 ISO 273 中等系列选取（M4→4.5，M5→5.5）。",
        ],
    },
    {
        "id": "enclosure_box",
        "name": "带盖盒体",
        "name_en": "Enclosure Box with Lid",
        "category": "enclosure",
        "summary": "开口朝上的参数化壳盒 + 平板盖（2 个实体），内腔四角带安装柱与盲孔。",
        "description": (
            "盒体外形 length×width×height，壁厚 wall、底厚同 wall，顶部开口；"
            "内腔四角各一根圆柱安装柱（post_d、高 post_h，自底板顶面起），柱顶向下有盲孔 "
            "post_hole_d（深 post_h，post_hole_d=0 表示无孔）；另有一块平板盖 "
            "length×width×lid_t 平放在盒体顶面 z=height 处（独立实体，未融合）。"
            "返回 Compound 含 2 个实体（盒体 + 盖）。"
        ),
        "process_tags": ["fdm", "cnc"],
        "parameters": [
            _p("length", "盒体长度", "mm", 80.0, 10.0, 400.0, "盒体外形 X 尺寸"),
            _p("width", "盒体宽度", "mm", 50.0, 10.0, 400.0, "盒体外形 Y 尺寸"),
            _p("height", "盒体高度", "mm", 30.0, 5.0, 300.0, "盒体外形 Z 尺寸（含底板）"),
            _p("wall", "壁厚", "mm", 2.5, 0.6, 20.0, "侧壁与底板的统一壁厚"),
            _p("lid_t", "盖板厚度", "mm", 2.0, 0.5, 30.0, "平板盖厚度"),
            _p("post_d", "安装柱外径", "mm", 6.0, 1.0, 50.0, "内腔四角圆柱安装柱外径"),
            _p("post_h", "安装柱高度", "mm", 6.0, 0.5, 250.0, "安装柱自底板上表面起的高度"),
            _p("post_hole_d", "安装柱盲孔直径", "mm", 2.5, 0.0, 40.0, "柱顶盲孔直径；0 = 不开孔"),
            _p("post_inset", "安装柱距外边", "mm", 8.0, 1.0, 200.0, "安装柱中心距相邻两侧外壁的距离（四角对称）"),
        ],
        "constraints": [
            {"id": "cavity_positive", "expr": "length - 2*wall >= 2.0 且 width - 2*wall >= 2.0", "message": "内腔至少 2×2 mm：length、width 均须比 2×wall 大至少 2.0 mm"},
            {"id": "cavity_depth_positive", "expr": "height - wall >= 1.0", "message": "内腔深度至少 1.0 mm（height - wall ≥ 1.0）"},
            {"id": "post_inside_cavity", "expr": "post_inset - post_d/2 >= wall", "message": "安装柱必须完全落在内腔里，不得穿出/贴穿侧壁：post_inset - post_d/2 ≥ wall"},
            {"id": "posts_not_overlapping", "expr": "length - 2*post_inset - post_d >= 1.0 且 width - 2*post_inset - post_d >= 1.0", "message": "四根安装柱两两之间至少留 1.0 mm 间隙"},
            {"id": "post_height_fits", "expr": "height - wall - post_h >= 0.0", "message": "安装柱不得高过盒口：post_h ≤ height - wall"},
            {"id": "post_hole_smaller", "expr": "post_hole_d == 0 或 post_d - post_hole_d >= 1.0", "message": "安装柱盲孔直径须至少比柱外径小 1.0 mm（每侧壁厚 ≥0.5 mm）；0 表示无孔"},
        ],
        "engineering_notes": [
            "盖板为无定位止口的平板简化件；需要定位唇边/密封槽时可在出图时追加（未建模）。",
            "FDM 打印盒体时底板易翘边，建议加 0.2–0.5 mm 首层防象脚补偿；壁厚 ≥1.2 mm 更稳妥。",
            "安装柱盲孔用于自攻螺丝或热熔铜螺母；孔径按所选紧固件供应商数据表确定，本模板仅给名义尺寸。",
        ],
    },
    {
        "id": "ribbed_gusset_plate",
        "name": "带加强筋安装板",
        "name_en": "Ribbed Gusset Plate",
        "category": "mounting_plate",
        "summary": "四角安装孔的底板 + 两条沿长度方向渐缩的三角加强筋（筋高线性降至 0）。",
        "description": (
            "底板 length×width×thickness，四角 4 个贯穿安装孔（孔心距相邻边 hole_inset）；"
            "底板上表面 z=thickness 立两条对称三角加强筋，筋厚 rib_thickness、"
            "筋中心距 width/2 ± rib_gap/2，在 x=0 处高 rib_height、沿 +X 线性收窄到 x=length 处为 0。"
        ),
        "process_tags": ["cnc", "fdm"],
        "parameters": [
            _p("length", "板长", "mm", 100.0, 20.0, 500.0, "底板长度 X"),
            _p("width", "板宽", "mm", 70.0, 20.0, 500.0, "底板宽度 Y"),
            _p("thickness", "底板厚度", "mm", 6.0, 1.0, 50.0, "底板厚度 Z"),
            _p("hole_d", "安装孔直径", "mm", 6.0, 1.0, 40.0, "四角通孔直径"),
            _p("hole_inset", "孔距相邻边", "mm", 10.0, 1.0, 150.0, "四角孔中心距相邻两条边的距离"),
            _p("rib_height", "加强筋高度", "mm", 15.0, 1.0, 200.0, "加强筋在 x=0 端的高度（自底板顶面起算）"),
            _p("rib_thickness", "加强筋厚度", "mm", 3.0, 1.0, 40.0, "加强筋沿 Y 向的厚度"),
            _p("rib_gap", "两筋中心距", "mm", 24.0, 1.0, 400.0, "两条加强筋中心的 Y 向间距"),
        ],
        "constraints": [
            {"id": "holes_inside_plate", "expr": "hole_inset - hole_d/2 >= 1.0", "message": "安装孔边距相邻两边至少 1.0 mm"},
            {"id": "holes_spaced_x", "expr": "length - 2*hole_inset >= hole_d + 2.0", "message": "X 向两角孔之间至少留 2.0 mm 材料"},
            {"id": "holes_spaced_y", "expr": "width - 2*hole_inset >= hole_d + 2.0", "message": "Y 向两角孔之间至少留 2.0 mm 材料"},
            {"id": "ribs_clear_holes", "expr": "width/2 - rib_gap/2 - rib_thickness/2 >= hole_inset + hole_d/2 + 0.5", "message": "外侧加强筋边缘须避开四角孔边至少 0.5 mm"},
            {"id": "ribs_not_overlapping", "expr": "rib_gap - rib_thickness >= 1.0", "message": "两条加强筋之间至少留 1.0 mm 间距"},
            {"id": "ribs_inside_width", "expr": "width - rib_gap - rib_thickness >= 2.0", "message": "两条加强筋外缘距板边至少各 1.0 mm"},
        ],
        "engineering_notes": [
            "三角加强筋在 x=length 端厚度降为 0（尖灭），实际加工/打印建议留 0.5–1 mm 最小端厚避免薄边崩缺。",
            "加强筋高厚比大于 6 时铣削易振刀，建议分多次走刀或降低筋高。",
            "底板承力时可按悬臂梁校核筋高；本模板只给几何，不做强度计算。",
        ],
    },
    {
        "id": "pulley_grooved",
        "name": "简易 V 槽带轮",
        "name_en": "Grooved Pulley (V-Groove)",
        "category": "power_transmission",
        "summary": "真实回转体 V 槽带轮：外径 od、轮宽 width、中心轴孔 bore_d、单条 V 槽。",
        "description": (
            "由 XZ 平面轮廓绕 Z 轴旋转 360° 得到：圆柱外径 od、宽 width（z∈[0,width]），"
            "中心通孔 bore_d；轮宽中央切一条 V 形槽，槽深 groove_depth（径向自外圆向内），"
            "槽型角 groove_angle_deg（槽底夹角），槽口宽 = 2·槽深·tan(槽型角/2)。"
        ),
        "process_tags": ["turning", "cnc", "fdm"],
        "parameters": [
            _p("od", "外径", "mm", 60.0, 6.0, 500.0, "带轮外径"),
            _p("width", "轮宽", "mm", 20.0, 2.0, 200.0, "带轮轴向宽度"),
            _p("bore_d", "轴孔直径", "mm", 10.0, 1.0, 400.0, "中心轴孔直径"),
            _p("groove_depth", "槽深", "mm", 5.0, 0.5, 80.0, "V 槽自外圆向内的径向深度"),
            _p("groove_angle_deg", "槽型角", "deg", 38.0, 20.0, 80.0, "V 槽两斜面夹角（常见 V 带轮 34–40°）"),
        ],
        "constraints": [
            {"id": "groove_fits_width", "expr": "width - 2*groove_depth*tan(groove_angle_deg/2) >= 2.0", "message": "V 槽槽口宽 = 2·槽深·tan(角/2) 后，两侧轮缘各至少留 1.0 mm"},
            {"id": "groove_leaves_rim", "expr": "od/2 - groove_depth - bore_d/2 >= 1.0", "message": "槽底与轴孔之间至少留 1.0 mm 径向肉厚"},
            {"id": "bore_smaller_than_od", "expr": "od - bore_d >= 4.0", "message": "轴孔须显著小于外径（od - bore_d ≥ 4.0 mm）"},
        ],
        "engineering_notes": [
            "V 带轮槽角随带轮直径变化（小直径用较小槽角 32–34°，大直径 38–40°）；本模板按名义角建模，不含齿形与键槽。",
            "回转体用 build123d revolve 真建模，体积可用帕普斯定理/圆环积分解析核对。",
            "实际带轮需键槽/顶丝孔与动平衡；高速场景请按机械设计手册校核。",
        ],
    },
    {
        "id": "t_slot_block",
        "name": "T 型槽滑块",
        "name_en": "T-Slot Slider Block",
        "category": "linear_motion",
        "summary": "矩形滑块，底面沿长度方向贯通一条 T 形槽（窄颈 + 宽腔），用于 T 型槽型材导轨。",
        "description": (
            "块体 length×width×height，底面 (z=0) 中心沿 X 贯通 T 形槽："
            "槽口窄颈宽 neck_w、高 neck_h（z∈[0,neck_h]）；"
            "槽腔宽 slot_w（> neck_w）、槽腔顶高 slot_h（z∈[neck_h,slot_h]）。"
        ),
        "process_tags": ["cnc", "fdm"],
        "parameters": [
            _p("length", "长度", "mm", 40.0, 5.0, 500.0, "沿 X 的滑块长度（槽贯通方向）"),
            _p("width", "宽度", "mm", 30.0, 5.0, 300.0, "沿 Y 的块宽"),
            _p("height", "高度", "mm", 20.0, 3.0, 200.0, "沿 Z 的块高"),
            _p("neck_w", "槽口宽度", "mm", 8.0, 1.0, 200.0, "底面窄颈槽口宽（对应型材槽口）"),
            _p("neck_h", "槽口高度", "mm", 4.0, 0.5, 150.0, "窄颈段高度（自底面起）"),
            _p("slot_w", "槽腔宽度", "mm", 16.0, 1.0, 250.0, "内部宽腔宽度，须大于槽口宽度"),
            _p("slot_h", "槽腔顶高", "mm", 10.0, 1.0, 190.0, "宽腔顶面距底面的高度，须大于 neck_h"),
        ],
        "constraints": [
            {"id": "slot_wider_than_neck", "expr": "slot_w - neck_w >= 1.0", "message": "槽腔宽 slot_w 至少比槽口宽 neck_w 大 1.0 mm"},
            {"id": "slot_higher_than_neck", "expr": "slot_h - neck_h >= 0.5", "message": "槽腔顶高 slot_h 至少比槽口高 neck_h 大 0.5 mm"},
            {"id": "side_walls", "expr": "width - slot_w >= 2.0", "message": "槽腔两侧壁厚至少各 1.0 mm（width - slot_w ≥ 2.0 mm）"},
            {"id": "top_wall", "expr": "height - slot_h >= 1.0", "message": "槽腔顶面至块顶至少留 1.0 mm 肉厚"},
        ],
        "engineering_notes": [
            "常见 2020/2040 铝型材 T 槽：槽口约 6 mm、腔宽约 10–12 mm；具体以型材供应商尺寸表为准。",
            "滑块常需顶面螺孔或侧面夹紧螺钉，本模板仅建贯通 T 槽基体。",
            "FDM 打印时槽口朝下需桥接（本题槽顶为平面，打印方向建议槽口朝上或分件）。",
        ],
    },
    {
        "id": "heatsink_fin_base",
        "name": "散热片底座",
        "name_en": "Heatsink Fin Base",
        "category": "thermal",
        "summary": "平板底座 + 等距平行直翅片阵列（翅片沿 X 通长、沿 Y 按 pitch 等距排列）。",
        "description": (
            "底板 length×width×base_t；上表面立 fin_count 片等截面矩形直翅片，"
            "每片厚 fin_t、高 fin_h、沿 X 通长，翅片中心沿 Y 等距 fin_pitch，整体在 Y 向居中。"
        ),
        "process_tags": ["cnc", "fdm"],
        "parameters": [
            _p("length", "底座长度", "mm", 60.0, 5.0, 500.0, "沿 X 的底座长度（翅片长度）"),
            _p("width", "底座宽度", "mm", 40.0, 5.0, 500.0, "沿 Y 的底座宽度"),
            _p("base_t", "底板厚度", "mm", 4.0, 1.0, 50.0, "底板厚度"),
            _p("fin_count", "翅片数", "mm", 8, 2, 60, "等距直翅片数量（整数）", kind="integer"),
            _p("fin_t", "翅片厚度", "mm", 2.0, 0.5, 20.0, "单片翅片沿 Y 向厚度"),
            _p("fin_h", "翅片高度", "mm", 20.0, 1.0, 300.0, "翅片高出底板顶面的高度"),
            _p("fin_pitch", "翅片中心距", "mm", 4.5, 0.6, 100.0, "相邻翅片中心距（pitch）"),
        ],
        "constraints": [
            {"id": "air_gap_between_fins", "expr": "fin_pitch - fin_t >= 1.0", "message": "相邻翅片间至少留 1.0 mm 风道间隙（fin_pitch - fin_t ≥ 1.0 mm）"},
            {"id": "fins_fit_width", "expr": "width - ((fin_count - 1)*fin_pitch + fin_t) >= 2.0", "message": "翅片阵列两侧距底座边至少各留 1.0 mm"},
        ],
        "engineering_notes": [
            "翅片越密换热面积越大，但风道过窄压降大；自然对流建议间隙 ≥5 mm，强制风冷可小至 1.5–2 mm。",
            "挤压铝型材散热器常用翅片厚 1.5–3 mm；铣削翅片高厚比大于 6 时易振刀。",
            "本模板为直翅片简化模型，不含圆角/拔模斜度与安装孔，传热性能需另行热仿真。",
        ],
    },
    {
        "id": "bearing_housing_pillow",
        "name": "轴承座/枕座简化件",
        "name_en": "Pillow Block Bearing Housing (Simplified)",
        "category": "bearing_bushing",
        "summary": "底板 + 横向圆柱轴承室的简化枕座：2 个底板安装通孔 + 贯穿轴承孔。",
        "description": (
            "矩形底板 length×width×base_t，两端各 1 个贯穿安装孔（孔心 x=bolt_inset 与 "
            "length-bolt_inset，y=width/2）；底板上方横置圆柱轴承室（轴线沿 Y），"
            "外径 housing_d、宽 housing_w（Y 向居中），圆心高度 zc = base_t + housing_d/2 - embed，"
            "即圆柱底部嵌入底板 embed；沿同一轴线贯穿轴承孔 bore_d。"
        ),
        "process_tags": ["cnc", "fdm"],
        "parameters": [
            _p("length", "底板长度", "mm", 120.0, 20.0, 600.0, "底板沿 X 的总长"),
            _p("width", "底板宽度", "mm", 50.0, 10.0, 400.0, "底板沿 Y 的总宽"),
            _p("base_t", "底板厚度", "mm", 10.0, 1.0, 80.0, "底板厚度（Z）"),
            _p("housing_d", "轴承室外径", "mm", 40.0, 5.0, 300.0, "圆柱轴承室外径"),
            _p("housing_w", "轴承室宽度", "mm", 25.0, 2.0, 300.0, "轴承室沿 Y 的轴向宽度"),
            _p("embed", "嵌入底板深度", "mm", 2.0, 0.5, 100.0, "圆柱轴承室底部嵌入底板的深度（保证融合与刚度）"),
            _p("bore_d", "轴承孔直径", "mm", 20.0, 1.0, 250.0, "沿 Y 贯穿轴承室的轴孔直径"),
            _p("bolt_d", "安装孔直径", "mm", 8.0, 1.0, 60.0, "底板两端安装通孔直径"),
            _p("bolt_inset", "安装孔距端边", "mm", 15.0, 1.0, 150.0, "安装孔中心距底板两端面的距离"),
        ],
        "constraints": [
            {"id": "housing_fits_length", "expr": "length - housing_d >= 2.0", "message": "轴承室外径须小于底板长度至少 2.0 mm"},
            {"id": "housing_fits_width", "expr": "width - housing_w >= 2.0", "message": "轴承室轴向宽度须小于底板宽度至少 2.0 mm"},
            {"id": "embed_shallow", "expr": "base_t - embed >= 0.5", "message": "嵌入深度须小于底板厚度至少 0.5 mm（embed ≤ base_t - 0.5）"},
            {"id": "bore_clears_base", "expr": "(housing_d - bore_d)/2 - embed >= 0.5", "message": "轴承孔不得切进底板：单边壁厚 (housing_d - bore_d)/2 须大于 embed + 0.5 mm"},
            {"id": "bolts_clear_housing", "expr": "length/2 - housing_d/2 - bolt_inset - bolt_d/2 >= 1.0", "message": "安装孔边须离轴承室外缘至少 1.0 mm"},
            {"id": "bolts_inside_plate", "expr": "bolt_inset - bolt_d/2 >= 1.0 且 width - bolt_d >= 2.0", "message": "安装孔须完整落在底板内（距端边 ≥1.0 mm，距宽边 ≥1.0 mm）"},
        ],
        "engineering_notes": [
            "真实枕式轴承座（如 UCP 系列）还含座圈止口、密封槽、润滑嘴与铸件圆角；本模板为简化机加/打印件。",
            "轴承孔公差与表面粗糙度按所选轴承外径（如 H7 配合）另标；本模板仅给名义几何。",
            "圆柱与底板相交处有尖角，实际建议加 R1–R3 过渡圆角减小应力集中。",
        ],
    },
]

_BY_ID: dict[str, dict[str, Any]] = {t["id"]: t for t in TEMPLATES}


# --------------------------------------------------------------------------- #
# 跨参数几何约束（纯函数，返回结构化 issue 列表）
# --------------------------------------------------------------------------- #
def _issue(constraint_id: str, fields: list[str], message: str) -> dict[str, Any]:
    return {
        "code": "CROSS_PARAM_CONSTRAINT",
        "constraint_id": constraint_id,
        "fields": fields,
        "message": message,
    }


def _v_shaft(p: Mapping[str, float]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if p["d1"] - p["d2"] < 0.5:
        out.append(_issue("diameter_steps_descending", ["d1", "d2"], "阶梯轴需 d1 > d2（至少相差 0.5 mm），当前 d1 - d2 < 0.5"))
    if p["d2"] - p["d3"] < 0.5:
        out.append(_issue("diameter_steps_descending", ["d2", "d3"], "阶梯轴需 d2 > d3（至少相差 0.5 mm），当前 d2 - d3 < 0.5"))
    if p["chamfer"] > min(p["d1"], p["d3"]) / 4.0:
        out.append(_issue("chamfer_fits_end_diameters", ["chamfer", "d1", "d3"], "倒角 chamfer 不能大于端部直径的 1/4"))
    if p["chamfer"] > p["l1"] or p["chamfer"] > p["l3"]:
        out.append(_issue("chamfer_fits_lengths", ["chamfer", "l1", "l3"], "倒角长度不能超过端段长度 l1 / l3"))
    return out


def _v_bushing(p: Mapping[str, float]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if p["flange_d"] - p["od"] < 1.0:
        out.append(_issue("flange_larger_than_sleeve", ["flange_d", "od"], "法兰外径 flange_d 至少比套筒外径 od 大 1.0 mm"))
    if p["od"] - p["bore_d"] < 1.0:
        out.append(_issue("sleeve_wall_min", ["od", "bore_d"], "套筒壁厚至少 0.5 mm（od - bore_d ≥ 1.0 mm）"))
    if p["length"] - p["flange_t"] < 0.5:
        out.append(_issue("flange_shorter_than_total", ["length", "flange_t"], "总长 length 必须比法兰厚度 flange_t 大至少 0.5 mm"))
    return out


def _v_standoff(p: Mapping[str, float]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if p["af"] - p["hole_d"] < 1.0:
        out.append(_issue("hole_fits_hex", ["af", "hole_d"], "通孔直径 hole_d 至少比对边宽度 af 小 1.0 mm（每侧壁厚 ≥0.5 mm）"))
    return out


def _v_u_bracket(p: Mapping[str, float]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if p["width"] - 2 * p["thickness"] < 1.0:
        out.append(_issue("inner_gap_positive", ["width", "thickness"], "两侧壁之间至少留 1.0 mm 净空（width - 2·thickness ≥ 1.0）"))
    if p["height"] - p["thickness"] - p["hole_d"] < 0.5:
        out.append(_issue("hole_clears_base", ["height", "thickness", "hole_d"], "侧壁孔不得切入底板：height - thickness - hole_d ≥ 0.5 mm"))
    if p["hole_inset"] - p["hole_d"] / 2.0 < 0.5 or p["depth"] - p["hole_inset"] - p["hole_d"] / 2.0 < 0.5:
        out.append(_issue("holes_inside_depth", ["hole_inset", "hole_d", "depth"], "两孔边距 Y 向前后端面至少 0.5 mm"))
    if p["depth"] - 2 * p["hole_inset"] < p["hole_d"] + 1.0:
        out.append(_issue("holes_not_overlapping", ["depth", "hole_inset", "hole_d"], "两个侧壁孔之间至少留 1.0 mm 材料"))
    return out


def _v_enclosure(p: Mapping[str, float]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if p["length"] - 2 * p["wall"] < 2.0 or p["width"] - 2 * p["wall"] < 2.0:
        out.append(_issue("cavity_positive", ["length", "width", "wall"], "内腔至少 2×2 mm：length、width 均须比 2·wall 大至少 2.0 mm"))
    if p["height"] - p["wall"] < 1.0:
        out.append(_issue("cavity_depth_positive", ["height", "wall"], "内腔深度至少 1.0 mm（height - wall ≥ 1.0）"))
    if p["post_inset"] - p["post_d"] / 2.0 < p["wall"]:
        out.append(_issue("post_inside_cavity", ["post_inset", "post_d", "wall"], "安装柱须完全落在内腔里：post_inset - post_d/2 ≥ wall"))
    if p["length"] - 2 * p["post_inset"] - p["post_d"] < 1.0 or p["width"] - 2 * p["post_inset"] - p["post_d"] < 1.0:
        out.append(_issue("posts_not_overlapping", ["length", "width", "post_inset", "post_d"], "四根安装柱两两之间至少留 1.0 mm 间隙"))
    if p["height"] - p["wall"] - p["post_h"] < 0.0:
        out.append(_issue("post_height_fits", ["height", "wall", "post_h"], "安装柱不得高过盒口：post_h ≤ height - wall"))
    if p["post_hole_d"] != 0.0 and p["post_d"] - p["post_hole_d"] < 1.0:
        out.append(_issue("post_hole_smaller", ["post_d", "post_hole_d"], "安装柱盲孔直径须至少比柱外径小 1.0 mm；0 表示无孔"))
    return out


def _v_ribbed(p: Mapping[str, float]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if p["hole_inset"] - p["hole_d"] / 2.0 < 1.0:
        out.append(_issue("holes_inside_plate", ["hole_inset", "hole_d"], "安装孔边距相邻两边至少 1.0 mm"))
    if p["length"] - 2 * p["hole_inset"] < p["hole_d"] + 2.0:
        out.append(_issue("holes_spaced_x", ["length", "hole_inset", "hole_d"], "X 向两角孔之间至少留 2.0 mm 材料"))
    if p["width"] - 2 * p["hole_inset"] < p["hole_d"] + 2.0:
        out.append(_issue("holes_spaced_y", ["width", "hole_inset", "hole_d"], "Y 向两角孔之间至少留 2.0 mm 材料"))
    if p["width"] / 2.0 - p["rib_gap"] / 2.0 - p["rib_thickness"] / 2.0 < p["hole_inset"] + p["hole_d"] / 2.0 + 0.5:
        out.append(_issue("ribs_clear_holes", ["width", "rib_gap", "rib_thickness", "hole_inset", "hole_d"], "外侧加强筋边缘须避开四角孔边至少 0.5 mm"))
    if p["rib_gap"] - p["rib_thickness"] < 1.0:
        out.append(_issue("ribs_not_overlapping", ["rib_gap", "rib_thickness"], "两条加强筋之间至少留 1.0 mm 间距"))
    if p["width"] - p["rib_gap"] - p["rib_thickness"] < 2.0:
        out.append(_issue("ribs_inside_width", ["width", "rib_gap", "rib_thickness"], "两条加强筋外缘距板边至少各 1.0 mm"))
    return out


def _v_pulley(p: Mapping[str, float]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    gw = 2.0 * p["groove_depth"] * math.tan(math.radians(p["groove_angle_deg"] / 2.0))
    if p["width"] - gw < 2.0:
        out.append(
            _issue(
                "groove_fits_width",
                ["width", "groove_depth", "groove_angle_deg"],
                f"V 槽槽口宽 {gw:.3f} mm，两侧轮缘各至少留 1.0 mm（width - 槽口宽 ≥ 2.0 mm）",
            )
        )
    if p["od"] / 2.0 - p["groove_depth"] - p["bore_d"] / 2.0 < 1.0:
        out.append(_issue("groove_leaves_rim", ["od", "groove_depth", "bore_d"], "槽底与轴孔之间至少留 1.0 mm 径向肉厚"))
    if p["od"] - p["bore_d"] < 4.0:
        out.append(_issue("bore_smaller_than_od", ["od", "bore_d"], "轴孔须比外径小至少 4.0 mm（od - bore_d ≥ 4.0 mm）"))
    return out


def _v_tslot(p: Mapping[str, float]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if p["slot_w"] - p["neck_w"] < 1.0:
        out.append(_issue("slot_wider_than_neck", ["slot_w", "neck_w"], "槽腔宽 slot_w 至少比槽口宽 neck_w 大 1.0 mm"))
    if p["slot_h"] - p["neck_h"] < 0.5:
        out.append(_issue("slot_higher_than_neck", ["slot_h", "neck_h"], "槽腔顶高 slot_h 至少比槽口高 neck_h 大 0.5 mm"))
    if p["width"] - p["slot_w"] < 2.0:
        out.append(_issue("side_walls", ["width", "slot_w"], "槽腔两侧壁厚至少各 1.0 mm（width - slot_w ≥ 2.0 mm）"))
    if p["height"] - p["slot_h"] < 1.0:
        out.append(_issue("top_wall", ["height", "slot_h"], "槽腔顶面至块顶至少留 1.0 mm 肉厚"))
    return out


def _v_heatsink(p: Mapping[str, float]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if p["fin_pitch"] - p["fin_t"] < 1.0:
        out.append(_issue("air_gap_between_fins", ["fin_pitch", "fin_t"], "相邻翅片间至少留 1.0 mm 间隙（fin_pitch - fin_t ≥ 1.0 mm）"))
    total = (p["fin_count"] - 1) * p["fin_pitch"] + p["fin_t"]
    if p["width"] - total < 2.0:
        out.append(_issue("fins_fit_width", ["width", "fin_count", "fin_pitch", "fin_t"], f"翅片阵列总宽 {total:.3f} mm，两侧距底座边至少各留 1.0 mm"))
    return out


def _v_pillow(p: Mapping[str, float]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if p["length"] - p["housing_d"] < 2.0:
        out.append(_issue("housing_fits_length", ["length", "housing_d"], "轴承室外径须小于底板长度至少 2.0 mm"))
    if p["width"] - p["housing_w"] < 2.0:
        out.append(_issue("housing_fits_width", ["width", "housing_w"], "轴承室轴向宽度须小于底板宽度至少 2.0 mm"))
    if p["base_t"] - p["embed"] < 0.5:
        out.append(_issue("embed_shallow", ["base_t", "embed"], "嵌入深度须小于底板厚度至少 0.5 mm（embed ≤ base_t - 0.5）"))
    if (p["housing_d"] - p["bore_d"]) / 2.0 - p["embed"] < 0.5:
        out.append(_issue("bore_clears_base", ["housing_d", "bore_d", "embed"], "轴承孔不得切进底板：(housing_d - bore_d)/2 - embed ≥ 0.5 mm"))
    if p["length"] / 2.0 - p["housing_d"] / 2.0 - p["bolt_inset"] - p["bolt_d"] / 2.0 < 1.0:
        out.append(_issue("bolts_clear_housing", ["length", "housing_d", "bolt_inset", "bolt_d"], "安装孔边须离轴承室外缘至少 1.0 mm"))
    if p["bolt_inset"] - p["bolt_d"] / 2.0 < 1.0 or p["width"] - p["bolt_d"] < 2.0:
        out.append(_issue("bolts_inside_plate", ["bolt_inset", "bolt_d", "width"], "安装孔须完整落在底板内（距端边/宽边 ≥1.0 mm）"))
    return out


_CROSS_VALIDATORS: dict[str, Callable[[Mapping[str, float]], list[dict[str, Any]]]] = {
    "shaft_stepped": _v_shaft,
    "bushing_flanged": _v_bushing,
    "spacer_standoff": _v_standoff,
    "u_bracket": _v_u_bracket,
    "enclosure_box": _v_enclosure,
    "ribbed_gusset_plate": _v_ribbed,
    "pulley_grooved": _v_pulley,
    "t_slot_block": _v_tslot,
    "heatsink_fin_base": _v_heatsink,
    "bearing_housing_pillow": _v_pillow,
}

EXPECTED_SOLID_COUNT: dict[str, int] = {
    "shaft_stepped": 1,
    "bushing_flanged": 1,
    "spacer_standoff": 1,
    "u_bracket": 1,
    "enclosure_box": 2,  # 盒体 + 平板盖（Compound）
    "ribbed_gusset_plate": 1,
    "pulley_grooved": 1,
    "t_slot_block": 1,
    "heatsink_fin_base": 1,
    "bearing_housing_pillow": 1,
}


# --------------------------------------------------------------------------- #
# 公开查询 / 校验 API
# --------------------------------------------------------------------------- #
def template_ids() -> list[str]:
    return [t["id"] for t in TEMPLATES]


def list_templates() -> list[dict[str, Any]]:
    """Return a deep copy of the template catalog metadata (ordered list)."""
    return copy.deepcopy(TEMPLATES)


def get_template(template_id: str | None) -> dict[str, Any] | None:
    if not isinstance(template_id, str):
        return None
    t = _BY_ID.get(template_id.strip())
    return copy.deepcopy(t) if t is not None else None


def default_params(template_id: str) -> dict[str, float | int]:
    t = _BY_ID.get(template_id)
    if t is None:
        raise KeyError(f"unknown template_id {template_id!r}")
    return {p["name"]: p["default"] for p in t["parameters"]}


def _num_issue(field: str, code: str, message: str, value: Any = None) -> dict[str, Any]:
    out: dict[str, Any] = {"code": code, "field": field, "message": message}
    if value is not None:
        out["value"] = repr(value)[:120]
    return out


def validate_params(template_id: str, params: Mapping[str, Any] | None = None) -> tuple[dict[str, float | int] | None, list[dict[str, Any]]]:
    """Validate + resolve parameters. Returns ``(resolved_params, issues)``.

    Missing parameters are filled from catalog defaults; any **provided** value that is
    unknown, wrongly typed (bool / non-number / NaN / non-integral for integer params)
    or outside its hard ``[min, max]`` bound is reported as a structured issue — never
    silently clamped or rounded. Cross-parameter constraints run only when the basic
    per-parameter checks are clean. ``resolved_params`` is ``None`` whenever there is
    at least one issue.
    """
    t = _BY_ID.get(template_id) if isinstance(template_id, str) else None
    if t is None:
        return None, [{"code": "UNKNOWN_TEMPLATE", "field": "template_id", "message": f"unknown template_id {template_id!r}"}]
    if params is None:
        given: Mapping[str, Any] = {}
    elif isinstance(params, Mapping):
        given = params
    else:
        return None, [{"code": "INVALID_PARAMETERS", "field": "params", "message": "params must be an object mapping parameter names to numbers"}]

    spec_by_name = {p["name"]: p for p in t["parameters"]}
    issues: list[dict[str, Any]] = []

    for key in given:
        if key not in spec_by_name:
            issues.append(_num_issue(str(key), "UNKNOWN_PARAMETER", f"unknown parameter {key!r}; allowed: {sorted(spec_by_name)}"))

    resolved: dict[str, float | int] = {}
    for spec in t["parameters"]:
        name = spec["name"]
        if name not in given:
            resolved[name] = spec["default"]
            continue
        raw = given[name]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            issues.append(_num_issue(name, "INVALID_PARAMETER_TYPE", f"{name} must be a finite number (got {type(raw).__name__})", raw))
            continue
        val = float(raw)
        if not math.isfinite(val):
            issues.append(_num_issue(name, "INVALID_PARAMETER_TYPE", f"{name} must be a finite number", raw))
            continue
        if spec["type"] == "integer":
            if not val.is_integer():
                issues.append(_num_issue(name, "INVALID_PARAMETER_TYPE", f"{name} must be an integer (got {val!r})", raw))
                continue
            if float(raw) != val:
                issues.append(_num_issue(name, "INVALID_PARAMETER_TYPE", f"{name} must be an integer (got {raw!r})", raw))
                continue
            ival = int(val)
            if ival < spec["min"] or ival > spec["max"]:
                issues.append(
                    _num_issue(name, "PARAM_OUT_OF_RANGE", f"{name}={ival} outside hard range [{spec['min']}, {spec['max']}] {spec['unit']}", raw)
                )
                continue
            resolved[name] = ival
        else:
            if val < float(spec["min"]) or val > float(spec["max"]):
                issues.append(
                    _num_issue(name, "PARAM_OUT_OF_RANGE", f"{name}={val} outside hard range [{spec['min']}, {spec['max']}] {spec['unit']}", raw)
                )
                continue
            resolved[name] = val

    if issues:
        return None, issues

    cross = _CROSS_VALIDATORS[template_id](resolved)  # type: ignore[arg-type]
    if cross:
        return None, cross
    return resolved, []


def templates_document() -> dict[str, Any]:
    """JSON-serializable payload for ``GET /api/v2/templates``."""
    return {
        "schema_version": TEMPLATE_SCHEMA_VERSION,
        "module": "part_templates",
        "title": "常见机械零件参数化模板库（选项 B 第三棒）",
        "disclaimer": TEMPLATE_DISCLAIMER,
        "note": "每个模板的默认参数均经真实 build123d 建模与解析公式核对；参数越界/跨参数冲突一律返回结构化错误，不静默修数。",
        "count": len(TEMPLATES),
        "process_tag_labels": dict(PROCESS_TAG_LABELS),
        "templates": list_templates(),
    }


__all__ = [
    "EXPECTED_SOLID_COUNT",
    "PROCESS_TAG_LABELS",
    "TEMPLATES",
    "TEMPLATE_DISCLAIMER",
    "TEMPLATE_SCHEMA_VERSION",
    "default_params",
    "get_template",
    "list_templates",
    "template_ids",
    "templates_document",
    "validate_params",
]
