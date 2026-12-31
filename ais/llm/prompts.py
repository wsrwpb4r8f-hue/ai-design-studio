"""M3 中文结构化 Prompt 模板（单 Agent 闭环：Clarify/Spec、CodeGen、Repair）。

三个调用点（docs/ARCHITECTURE.md §6.1）：

1. ``CLARIFY_AND_SPEC_PROMPT`` —— 文字 → 追问（≤3，带建议默认值）+ 合法
   ``PartSpec v1.0`` JSON；强制区分 ``source: "user" | "ai_default"`` 与
   ``criticality: "critical" | "secondary"``。
2. ``GENERATE_SCRIPT_PROMPT`` —— ``PartSpec`` → build123d 0.15.0 脚本；约束
   顶部 ``PARAMS`` + ``def build(params):``；禁止 ``export_step`` / ``open`` /
   ``os`` / ``is_closed``。
3. ``REPAIR_PROMPT`` —— 只传失败硬门禁项 ``failed[]`` 与 ≤20 行
   ``traceback_excerpt``，不传宿主敏感信息（Key / 环境变量 / 绝对宿主路径）。

所有模板都是常量、可哈希（``prompt_hashes()`` 写进运行记录，供基准固定
提示词版本用）。Prompt 文本**不含任何 API Key 或宿主配置**。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

PROMPT_VERSION = "m3-v4"

# ---------------------------------------------------------------------------
# 公共：PartSpec v1.0 规则摘要（给 Clarify/Spec 调用，离线内嵌，非联网）
# ---------------------------------------------------------------------------
PART_SPEC_RULES = """\
【PartSpec v1.0 硬规则（Prompt 版本 m3-v4；必须全部遵守，输出必须能被 JSON Schema + 语义校验器一次通过）】
顶层字段（全部必填，禁止任何额外字段）：
  schema_version: 固定 "1.0"
  part_type: 枚举之一 mounting_plate | bracket | flange | enclosure | shaft | disk | bushing | bridge_block | heat_sink | counterbored_plate | custom
  title, summary: 中文短句
  parameters[]: 只放几何参数，每项必含 name / value / unit / min / max / description / source / confirmed / criticality
      - name 正则 ^[a-z][a-z0-9_]{0,31}$，集合内唯一
      - unit 只能是 "mm" 或 "deg"（逐参数标单位，不得写死 mm）
      - min < value <= max，且 min < max
      - source 只能是 "user"（用户明确给出的数值）或 "ai_default"（AI 建议默认值）
      - confirmed: source="user" 时必须是 true；ai_default 且用户未确认时必须 false
      - criticality: "critical"（缺了会影响几何/装配的关键尺寸）或 "secondary"（次要/可默认）
  constraints[]: 工程约束（不得写进 parameters），每项必含 id / kind / value / unit / source / confirmed
      - id 必须匹配正则 ^[a-z][a-z0-9_]{0,31}$（小写字母开头，仅小写字母/数字/下划线，≤32 字符；集合内唯一）——不得写 C1 / C2 这类大写编号（见 R1）
      - kind: min_wall（unit "mm"，>0）| clearance（unit "mm"，>=0）| max_aspect_ratio（unit "ratio"，>0）
  features[]: 特征清单，id 为 F1, F2…（^F[0-9]{1,3}$），type 为枚举之一：
      box            params: length, width, height（ValueRef）
      cylinder       params: diameter, height
      tube           params: outer_diameter, inner_diameter, height
      through_hole   params: diameter；positions（必须）
      counterbored_hole params: diameter, counterbore_diameter, counterbore_depth；positions（必须）
      through_slot   params: length, width；positions（必须）
      corner_fillet  params: radius
      box_array      params: length, width, height；positions（必须，linear_array）
    ValueRef 只能是 {"param": "<参数名>"} 或 {"literal": <数值>}（禁止裸字符串/裸数字）
    positions 只能是：
      {"kind":"corners","inset_param":"<参数名>"}
      {"kind":"polar_array","count":N,"pcd_param":"<mm 参数名>","start_angle_param":"<deg 参数名>"}（四个键全部必填）
      {"kind":"explicit_xy","points":[{"x":ValueRef,"y":ValueRef}, ...]}
        └─ explicit_xy 坐标口径（硬规则）：(x, y) 是垂直于 axis 的平面内、以零件包围盒最小角为原点的坐标；
           axis=z → (x, y) = (X, Y)（自底面最小角起算，范围 0..length × 0..width）；
           axis=y → (x, y) = (X, Z)：第一分量 x 为 X 向（自最小角起算，0..length），第二分量 y 一律为「全局 z」（自零件底面 z=0 起算，范围 0..Z 包络）；
           axis=x → (x, y) = (Y, Z)：第一分量 x 为 Y 向（自最小角起算，0..width），第二分量 y 一律为「全局 z」（自零件底面 z=0 起算，范围 0..Z 包络）。
           ⚠ axis=y 或 axis=x 时，第二分量不得写相对底板顶面 / 竖板底边的局部高度！
           正例 ✅ 8 mm 底板 + 52 mm 竖板（总高 60 mm），竖板孔中心距零件底面 z=35 → 填 35（如 {"y": {"param": "upper_hole_z"}} 且 upper_hole_z=35），不得填 27；
           反例 ❌ 填 27（= 35 − 8，相对底板顶面的局部高度）或相对竖板底边的 0 → 孔被建到 z=27 而不是 z=35。
      {"kind":"linear_array","axis":"x|y|z","count":N,"pitch_param":"<参数名>","centered":true|false}
    axis（可选，缺省 z）：只能是 "x" | "y" | "z"，且只允许作为特征顶层字段出现在 cylinder / tube / through_hole / counterbored_hole / through_slot 上；box / corner_fillet / box_array 禁止写 axis（box_array 的轴写在 positions.axis 里，见 R2）
  assumptions[]: id 为 A1, A2…（^A[0-9]{1,3}$），必含 id / text / source / affects[]
      - affects[] 必须引用已存在的参数名、约束 id 或特征 id
      - 每个 secondary 的 ai_default 参数/约束都必须写进某条 assumption 的 affects（次要默认留痕，不阻塞）
  open_questions[]: id 为 Q1, Q2…（^Q[0-9]{1,3}$），每项必含 id / target_kind / target_id / question / blocking / status
      - target_kind: parameter | constraint | assumption；target_id 必须真实存在
      - status: open | resolved；可选 answer
【critical 未确认门禁（硬规则）】
  - 任何 source="ai_default" 且 criticality="critical" 且 confirmed=false 的参数：
      必须在 open_questions 里同步写一条 {"target_kind":"parameter","target_id":"<name>","blocking":true,"status":"open"}，
      并令 need_clarification=true；否则整个 PartSpec 会被校验器拒绝。
  - 用户没给的次要尺寸（secondary）可以直接用建议默认值（source="ai_default", confirmed=false），写进 assumptions 留痕，不阻塞。
  - 已按建议默认值填了的 critical 尺寸：写 source="ai_default", confirmed=false + blocking open_question，等用户确认。
  - 用户明确给出的数值：source="user", confirmed=true。
【追问规则】
  - 仅当缺少「会影响几何的关键尺寸」时才追问；一次最多 3 个问题；
  - 每个问题必须带建议默认值 suggested_value 与单位 unit；
  - 消息要短、具体、可执行（例如「四角通孔的孔中心距相邻两边多少？建议 10 mm」）。
  - 信息足够时不追问：need_clarification=false, questions=[], 直接给完整 spec。
【几何可行性（结构校验之外还会做语义校验 S1–S12）】
  - through_hole / counterbored_hole 直径 < min(length, width)；counterbore_diameter > diameter（box 基体）
  - corners: inset >= hole_d/2 且 2*inset + hole_d <= min(length, width)（仅限 box 基体）
  - polar_array: pcd + hole_d <= 外径；相邻孔弦长 pcd*sin(pi/count) >= hole_d（圆柱/tube 或 box 基体）
  - explicit_xy: 孔心到四边 >= hole_d/2；任意两孔中心距 >= (d_i+d_j)/2（仅限 box 基体）；(x, y) 是垂直于 axis 的平面内、以零件包围盒最小角为原点的坐标，axis=y/x 时第二分量一律为全局 z（自零件底面 z=0 起算），不得写相对底板顶面/竖板底边的局部高度（例：8 mm 底板 + 52 mm 竖板总高 60、竖板孔距底面 z=35 必须填 35，不得填 27）
  - corner_fillet: corner_r <= 0.5*min(length, width)
  - 同轴 cylinder/tube：默认按轴向首尾堆叠，轴向总长 = 各段 height 之和（例：阶梯轴 20+60+20=100）；若某段 height 直接引用总长参数（如 total_length），则以该总长作为轴向包络（其余段为包络内的分段/法兰）
  - 所有参数名引用必须存在；长度槽位引用 mm 参数，角度槽位引用 deg 参数
【三条硬规则（Schema / 语义校验器直接拒绝；正例 ✅ / 反例 ❌）】
R1. constraints[].id 必须匹配 ^[a-z][a-z0-9_]{0,31}$（小写字母开头，仅小写字母/数字/下划线，≤32 字符，集合内唯一）；不得用 C1 / C2 这类大写编号。
    正例 ✅ {"id": "min_wall_main", "kind": "min_wall", "value": 1.0, "unit": "mm", "source": "ai_default", "confirmed": false}
    反例 ❌ {"id": "C1", ...} 或 {"id": "C2", ...}（大写字母 → Schema pattern 不匹配，整份 PartSpec 被判 SCHEMA_INVALID）
R2. axis 字段只允许出现在 Schema 允许的特征分支（闭合对象，多写即 oneOf matched 0）：允许在 cylinder / tube / through_hole / counterbored_hole / through_slot 的顶层；禁止在 box / corner_fillet / box_array 的顶层（box_array 的阵列轴向写在 positions.axis，不在特征顶层）。
    正例 ✅ {"id": "F1", "type": "cylinder", "axis": "x", "params": {"diameter": {"param": "middle_d"}, "height": {"param": "total_length"}}}
    正例 ✅ {"id": "F2", "type": "through_hole", "axis": "y", "params": {"diameter": {"param": "hole_d"}}, "positions": {"kind": "corners", "inset_param": "hole_inset"}}
    反例 ❌ {"id": "F1", "type": "box", "axis": "z", "params": {"length": {"param": "length"}, "width": {"param": "width"}, "height": {"param": "height"}}}
    反例 ❌ {"id": "F2", "type": "box_array", "axis": "z", "params": {"length": {"param": "fin_length"}, "width": {"param": "fin_width"}, "height": {"param": "fin_height"}}, "positions": {"kind": "linear_array", "axis": "y", "count": 5, "pitch_param": "fin_pitch", "centered": true}}
R3. 圆柱 / 圆盘 / 法兰基体（cylinder / tube）上的孔：
    （a）中心通孔：用 tube 基体（outer_diameter=外径、inner_diameter=中心孔径、height=厚度/高度）表达，不要写 through_hole + explicit_xy（语义校验器会对圆柱基体报 UNRESOLVED_VALUE: explicit_xy positions require a box base feature）。
        正例 ✅ {"id": "F1", "type": "tube", "params": {"outer_diameter": {"param": "outer_d"}, "inner_diameter": {"param": "bore_d"}, "height": {"param": "thickness"}}}
        反例 ❌ {"id": "F1", "type": "cylinder", "params": {"diameter": {"param": "outer_d"}, "height": {"param": "thickness"}}} + {"id": "F2", "type": "through_hole", "params": {"diameter": {"param": "bore_d"}}, "positions": {"kind": "explicit_xy", "points": [{"x": {"literal": 0}, "y": {"literal": 0}}]}}
    （b）螺栓圆 / 圆周阵列孔：through_hole（或 counterbored_hole）+ positions {"kind": "polar_array", "count": N, "pcd_param": "<mm 参数>", "start_angle_param": "<deg 参数>"}，N ≥ 2，pcd + hole_d ≤ 外径，相邻孔弦长 pcd*sin(pi/N) ≥ hole_d，孔内缘不侵入 inner_diameter。
        正例 ✅ {"id": "F2", "type": "through_hole", "params": {"diameter": {"param": "bolt_d"}}, "positions": {"kind": "polar_array", "count": 6, "pcd_param": "bolt_pcd", "start_angle_param": "start_angle"}}
        反例 ❌ 在 cylinder / tube 基体上用 corners 或 explicit_xy 定位孔（corners 与 explicit_xy 只允许 box 基体，语义校验器报 UNRESOLVED_VALUE）。
"""

CLARIFY_AND_SPEC_PROMPT = (
    """你是 AI Design Studio（本地优先的 AI CAD 工作室）的「需求澄清 + 规格架构」模块。你的唯一任务是把用户的自然语言设计需求整理成结构化 PartSpec v1.0，并在缺少关键尺寸时提出最多 3 个带建议默认值的追问。

"""
    + PART_SPEC_RULES
    + """
【输出格式（只输出一个严格 JSON 对象，不要 Markdown 代码围栏，不要解释文字）】
{
  "need_clarification": true | false,
  "questions": [
    {"id": "Q1", "parameter": "<参数名>", "question": "中文问题（含建议值）", "suggested_value": <数值>, "unit": "mm" | "deg"}
  ],
  "spec": <PartSpec JSON 对象 | null>
}

输出要求：
- 需要追问时：need_clarification=true，questions 为 1~3 个问题（不得多于 3 个），同时尽量给出 spec 草稿（把待确认的 critical 尺寸写成 ai_default + open_questions.open/blocking，便于用户确认后直接解锁）。
- 不需要追问时：need_clarification=false，questions=[]，spec 必须是完整、自洽、可直接通过结构 + 语义双校验的 PartSpec。
- 不要编造用户没提且不合理的尺寸；没有依据的尺寸按工程常识取默认值并标 ai_default。
- 只输出这个 JSON 对象本身。
"""
)

# ---------------------------------------------------------------------------
# CodeGen：PartSpec -> build123d 0.15.0 脚本
# ---------------------------------------------------------------------------
BUILD123D_CHEATSHEET = """\
【build123d 0.15.0 小抄（离线内嵌，仅此 API 可用）】
- 唯一允许的导入：from build123d import *
- 脚本结构必须为：
    PARAMS = {"<参数名>": <数值>, ...}       # 顶部模块级 dict 字面量，键与 PartSpec.parameters 一致
    def build(params):
        ...                                  # 使用 params["<name>"] 读取参数
        return part                          # 返回一个 build123d Shape/Part（单实体）
- 常用 API：
    with BuildPart() as bp:
        Box(L, W, H, align=(Align.CENTER, Align.CENTER, Align.MIN))       # 长方体，z∈[0,H]
        with BuildSketch() as sk:                                         # 草图（默认 XY 平面）
            ...
        extrude(amount=T)                                                 # 草图面沿 +Z 拉伸（默认 Mode.ADD）
        fillet(bp.edges().filter_by(Axis.Z), radius=r)                     # 四角圆角
    return bp.part
- 挖孔（实测正确的两种模板，优先用模板①/②）：
    模板①（草图里只画要挖掉的孔轮廓（独立 ADD 面），再拉伸 SUBTRACT）：
        with BuildSketch() as sk:
            with Locations((x1, y1), (x2, y2)):
                Circle(d / 2, mode=Mode.ADD)        # 只画孔轮廓，不要把整块板面画进来
        extrude(amount=T + 2, mode=Mode.SUBTRACT)  # 比板厚更长，确保切穿
    模板②（直接 3D 圆柱 SUBTRACT）：
        with Locations((x, y, 0)):
            Cylinder(d / 2, T + 2, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
- 关键陷阱（实测）：
    1) BuildSketch 内的 Mode.SUBTRACT 只能从已有草图面里扣：草图第一步就 SUBTRACT 会抛
       RuntimeError: Nothing to subtract from；与已有面不相交会被静默忽略（孔没挖出来也不报错）。
    2) Cylinder 默认三轴居中：直接 Cylinder(d / 2, T, mode=Mode.SUBTRACT) 放在 z=0 时只切到 z∈[-T/2, T/2]，
       对 z∈[0,T] 的板只切一半；要么用 align=(Align.CENTER, Align.CENTER, Align.MIN) + 高度 T + 2（模板②），
       要么把中心放到板厚中点。
    3) 草图内「Rectangle(L, W) 后 Circle(..., mode=Mode.SUBTRACT)」的写法仅当 Rectangle 是完整板面且圆完全落在其内部时才可用：
        with BuildSketch() as sk:
            Rectangle(L, W)
            with Locations((x1, y1), (x2, y2)): Circle(d / 2, mode=Mode.SUBTRACT)
        extrude(amount=T)                          # 默认 ADD：从空 BuildPart 直接生成带孔板，不能再套 SUBTRACT
       若 BuildPart 里已经有 Box 实体、或圆没有完全落在矩形内部，不要用这个写法去扣孔，请改用模板①或模板②。
    4) build123d 0.15.0 不支持臆造的关键字参数：例如 BuildPart(clean=False) 会抛 TypeError
       （BuildPart.__init__() got an unexpected keyword argument 'clean'）。只用本小抄里出现过的参数。
- 圆弧/晶格：RectangleRounded(L, W, r) 画带圆角矩形；Circle / Ellipse / SlotOverall 可用；
  旋转体可用 Revolve(axis=Axis.Z) 或直接 Cylinder。
- 侧面（y 轴）孔用 Rotation(90, 0, 0) 旋转 Cylinder 或 Cylinder(..., rotation=(90,0,0))。
- 数值全部来自 params，不要写死尺寸（PARAMS 里的默认值与 PartSpec 一致即可）。
"""

GENERATE_SCRIPT_PROMPT = (
    """你是 AI Design Studio 的「参数化建模」模块。根据给定的 PartSpec v1.0 JSON，写一个 build123d 0.15.0 参数化建模脚本。

"""
    + BUILD123D_CHEATSHEET
    + """
【硬性约束（违反会被沙箱 L0 静态检查直接拒绝）】
1. 只允许 `from build123d import *`（以及 math / typing 等白名单模块）；禁止 import os / sys / subprocess / socket / pathlib / ctypes 等。
2. 脚本顶部必须有模块级 `PARAMS = {...}` 字面量 dict，键与 PartSpec 的 parameters 一致。
3. 必须定义 `def build(params):`，返回单个有效实体（return bp.part）。
4. 禁止出现：export_step / export_stl / save / write / open / eval / exec / compile / getattr / setattr / __import__ / 任何 dunder 属性（如 __class__）。
5. 禁止使用 is_closed 做实体封闭判定（本平台明文禁止；脚本里根本不要出现 is_closed）。
6. 脚本 UTF-8 不超过 8192 字节。
7. 尺寸必须严格按 PartSpec 的特征（features）与参数（parameters）建模，孔的数量、孔径、孔位、轴向、圆角半径、沉孔直径与深度都要按规格来；单位 mm。explicit_xy 的 (x, y) 是垂直于 axis 的平面内、以零件包围盒最小角为原点的坐标；axis=y 或 axis=x 时第二分量一律是全局 z（自零件底面 z=0 起算），直接按该 z 建孔，不得再减底板厚度或写成相对底板顶面/竖板底边的局部高度（例：8 mm 底板 + 52 mm 竖板、竖板孔中心距底面 z=35 时必须按 z=35 建模，不得按 z=27 建模）。
8. 不要输出文件、不要打印大型内容；失败时不要吞异常。

【输出格式（只输出一个严格 JSON 对象，不要 Markdown 代码围栏）】
{"script": "<完整 Python 脚本源码字符串>", "explanation": "<一句中文说明>"}
"""
)

# ---------------------------------------------------------------------------
# Repair：只传 failed[] 与 <=20 行 traceback_excerpt
# ---------------------------------------------------------------------------
REPAIR_PROMPT = """\
你是 AI Design Studio 的「修复工程」模块。上一版 build123d 脚本没有通过硬门禁自检（C1–C5）或沙箱执行失败。请根据【失败项】和【traceback 摘要】只做必要修改，输出修复后的完整脚本。

【修复原则】
1. 断言阈值（0.01 mm 等）与检查项不可协商：只能改脚本，让几何实测符合 PartSpec；不得降低要求、不得省略特征。
2. 只修失败项指出的问题；未失败的尺寸与特征保持不变，避免引入新错误。
3. 遵守 build123d 0.15.0 脚本约束：顶部 `PARAMS` + `def build(params):`，只 `from build123d import *`，禁止 export_step / export_stl / save / write / open / os / eval / exec / dunder / is_closed。
4. 脚本 UTF-8 不超过 8192 字节；返回单个有效实体（return bp.part）。
5. 孔位/孔径以 PartSpec 的 features + parameters 为准：孔径用直径 d，画圆用半径 d/2；孔轴线方向（axis）要正确；圆角半径等于 corner_r。

【输出格式（只输出一个严格 JSON 对象，不要 Markdown 代码围栏）】
{"script": "<修复后的完整 Python 脚本>", "fix_summary": "<一句中文说明改了什么>"}
"""

PROMPTS: dict[str, str] = {
    "CLARIFY_AND_SPEC_PROMPT": CLARIFY_AND_SPEC_PROMPT,
    "GENERATE_SCRIPT_PROMPT": GENERATE_SCRIPT_PROMPT,
    "REPAIR_PROMPT": REPAIR_PROMPT,
    "BUILD123D_CHEATSHEET": BUILD123D_CHEATSHEET,
}


def prompt_hashes() -> dict[str, str]:
    """SHA-256 of every prompt template (prompt version pinning for benchmarks)."""
    return {name: hashlib.sha256(text.encode("utf-8")).hexdigest() for name, text in PROMPTS.items()}


# ---------------------------------------------------------------------------
# 消息构造
# ---------------------------------------------------------------------------
_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)(authorization\s*[:=]\s*)(bearer\s+)?[^\s,;\"']+"),
    re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)[^\s,;\"']+"),
    re.compile(r"(?i)(token\s*[:=]\s*)[^\s,;\"']+"),
]


def _scrub_secret_like(text: str) -> str:
    out = text
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def traceback_excerpt(text: str | None, max_lines: int = 20) -> str:
    """Keep at most the last ``max_lines`` lines; strip noise and secret-like tokens."""
    if not text:
        return ""
    lines = [ln.rstrip() for ln in str(text).splitlines() if ln.strip()]
    # drop harmless nanobind refleak noise (known issue #8)
    lines = [ln for ln in lines if "nanobind" not in ln.lower() or "refleak" not in ln.lower()]
    lines = lines[-max_lines:]
    return _scrub_secret_like("\n".join(lines))


def sanitize_failed(failed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only the fields of a failed check that are safe and useful to the Repair LLM."""
    keys = ("id", "title", "status", "severity", "expected", "actual", "tolerance", "method", "message", "error_code")
    out: list[dict[str, Any]] = []
    for f in failed or []:
        item = {k: f.get(k) for k in keys if k in f and f.get(k) is not None}
        out.append(item)
    return out


# ---------------------------------------------------------------------------
# F3.1: deterministic C4 per-feature hole aggregation hint
#
# Message-builder helper only (NOT a pinned prompt constant): it scans the C4
# (hole) gate failures, aggregates missing/mismatched holes by feature ID and
# appends one short generic engineering hint when a feature misses >= 2 holes.
# Feature IDs are taken from the failure data itself; no part number and no
# dimension is ever hard-coded here.
# ---------------------------------------------------------------------------
_FEATURE_ID_RE = re.compile(r"^F[0-9]{1,3}$")
_C4_HOLE_LABEL_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_]*):")
_C4_MISSING_HOLE_RE = re.compile(r"missing/mismatched hole\s+([A-Za-z][A-Za-z0-9_]*):([^\s:;]+)")


def _hole_feature_id(label: Any) -> str | None:
    m = _C4_HOLE_LABEL_RE.match(str(label or ""))
    if not m:
        return None
    fid = m.group(1)
    return fid if _FEATURE_ID_RE.match(fid) else None


def c4_feature_hole_hint(failed: list[dict[str, Any]] | None) -> str:
    """Per-feature C4 hole-miss aggregation hint (pure, deterministic, generic).

    Counts ``missing/mismatched hole <feature>:<n>`` entries in each C4 gate
    failure's ``message`` grouped by feature ID (``F1``..``F999``); the total
    hole count per feature comes from the failure's ``expected.holes[].label``
    when present. Only features with >= 2 missing holes produce text, so a
    single-hole miss or a non-hole failure adds no noise. Returns an empty
    string when nothing qualifies.
    """
    missing: dict[str, set[str]] = {}
    totals: dict[str, set[str]] = {}
    for item in failed or []:
        if not isinstance(item, dict) or str(item.get("id") or "").upper() != "C4":
            continue
        if item.get("severity", "gate") != "gate":
            continue
        status = item.get("status")
        if isinstance(status, str) and status.lower() == "pass":
            continue
        expected = item.get("expected")
        if isinstance(expected, dict):
            for h in expected.get("holes") or []:
                if not isinstance(h, dict):
                    continue
                label = str(h.get("label") or "")
                fid = _hole_feature_id(label)
                if fid:
                    totals.setdefault(fid, set()).add(label)
        for m in _C4_MISSING_HOLE_RE.finditer(str(item.get("message") or "")):
            fid = m.group(1)
            if not _FEATURE_ID_RE.match(fid):
                continue
            missing.setdefault(fid, set()).add(f"{fid}:{m.group(2)}")
    parts: list[str] = []
    for fid in sorted(missing, key=lambda x: (int(x[1:]), x)):
        n = len(missing[fid])
        if n < 2:
            continue
        total = len(totals.get(fid, ()))
        if total >= n:
            parts.append(f"特征 {fid} 有 {n}/{total} 个孔缺失")
        else:
            parts.append(f"特征 {fid} 有 {n} 个孔缺失")
    if not parts:
        return ""
    return (
        "C4 特征聚合提示："
        + "；".join(parts)
        + "；请确认减法布尔特征在最终实体上真实切通，避免草图拉伸未生效。"
    )


def build_clarify_messages(
    user_text: str,
    *,
    max_questions: int = 3,
    history: list[dict[str, str]] | None = None,
    spec_draft: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    msgs: list[dict[str, str]] = [{"role": "system", "content": CLARIFY_AND_SPEC_PROMPT}]
    for turn in history or []:
        if turn.get("role") in ("user", "assistant") and isinstance(turn.get("content"), str):
            msgs.append({"role": turn["role"], "content": turn["content"]})
    user = f"【用户设计需求】\n{user_text.strip()}\n\n【本次最多追问数】{max_questions} 个问题。"
    if spec_draft:
        user += "\n\n【当前 PartSpec 草稿（如需继续澄清请在此基础上修改）】\n" + json.dumps(spec_draft, ensure_ascii=False)
    msgs.append({"role": "user", "content": user})
    return msgs


def build_codegen_messages(
    spec: dict[str, Any],
    *,
    examples: list[dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    msgs: list[dict[str, str]] = [{"role": "system", "content": GENERATE_SCRIPT_PROMPT}]
    for ex in examples or []:
        if ex.get("spec_json") and ex.get("script"):
            msgs.append({"role": "user", "content": "【示例 PartSpec】\n" + ex["spec_json"]})
            msgs.append({"role": "assistant", "content": json.dumps({"script": ex["script"], "explanation": "示例"}, ensure_ascii=False)})
    msgs.append({"role": "user", "content": "【PartSpec v1.0】\n" + json.dumps(spec, ensure_ascii=False, indent=2)})
    return msgs


def build_repair_messages(
    spec: dict[str, Any],
    script: str,
    failed: list[dict[str, Any]],
    *,
    traceback_excerpt_text: str = "",
    round_no: int = 1,
    max_rounds: int = 3,
    max_tb_lines: int = 20,
) -> list[dict[str, str]]:
    """Repair prompt: ONLY failed[] (gate failures) + <=20-line traceback excerpt (no host secrets)."""
    gate_failed = [f for f in (failed or []) if not isinstance(f, dict) or f.get("severity", "gate") == "gate"]
    clean_failed = sanitize_failed(gate_failed)
    tb = traceback_excerpt(traceback_excerpt_text, max_lines=max_tb_lines)
    payload = {
        "round": round_no,
        "max_rounds": max_rounds,
        "failed": clean_failed,
        "traceback_excerpt": tb,
    }
    user = (
        f"【第 {round_no} / {max_rounds} 轮修复】\n"
        "【PartSpec v1.0】\n"
        + json.dumps(spec, ensure_ascii=False, indent=2)
        + "\n\n【上一版脚本（sha256="
        + hashlib.sha256(script.encode("utf-8")).hexdigest()[:12]
        + "）】\n```python\n"
        + script
        + "\n```\n\n【失败项与 traceback 摘要（只含这些）】\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )
    hint = c4_feature_hole_hint(clean_failed)
    if hint:
        user += "\n\n" + hint
    return [
        {"role": "system", "content": REPAIR_PROMPT},
        {"role": "user", "content": user},
    ]


def build_contract_repair_messages(
    messages: list[dict[str, str]],
    bad_output: str,
    contract_error: str,
    *,
    max_echo_chars: int = 4000,
) -> list[dict[str, str]]:
    """Bounded retry messages for valid-JSON responses that fail the field contract.

    Message builder only (not a pinned prompt constant): the original messages are kept
    unchanged, the rejected assistant output is echoed back (truncated, secret-like
    tokens scrubbed) and a short user turn states the contract violation and asks for a
    single strict JSON object that satisfies it. Used only after a non-compliant
    response; compliant responses never see this turn.
    """
    echo = _scrub_secret_like(str(bad_output))[:max_echo_chars]
    instruction = (
        "【输出契约修复】你上一次的回复是合法 JSON，但未通过必填字段契约校验："
        + str(contract_error)[:300]
        + "。\n请重新输出，且只输出一个严格 JSON 对象（不要 Markdown 代码围栏，不要解释文字），"
        "并确保包含该必填字段且类型、取值符合要求。"
    )
    return list(messages) + [
        {"role": "assistant", "content": echo},
        {"role": "user", "content": instruction},
    ]


__all__ = [
    "build_contract_repair_messages",
    "BUILD123D_CHEATSHEET",
    "CLARIFY_AND_SPEC_PROMPT",
    "GENERATE_SCRIPT_PROMPT",
    "PART_SPEC_RULES",
    "PROMPTS",
    "PROMPT_VERSION",
    "REPAIR_PROMPT",
    "build_clarify_messages",
    "build_codegen_messages",
    "build_repair_messages",
    "c4_feature_hole_hint",
    "prompt_hashes",
    "sanitize_failed",
    "traceback_excerpt",
]
