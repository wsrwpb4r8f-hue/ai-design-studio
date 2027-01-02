"""D2 提示词工程：确定性规则抽取（自然语言需求文本 → 结构化字段）。

⚠️ 口径声明
-----------
* 这里是**确定性正则/关键词规则**抽取，不是 LLM / 自然语言理解模型；零外呼、零密钥。
* 只抽取文本中明确出现的字段；**不猜测未出现的需求**（默认补齐在 ``revision.py`` 里
  以「假设」形式显式标注，绝不当成用户原话）。
* 文本先做 NFKC 规范化（全角数字/全角标点等）再匹配；``original_text`` 始终保留
  调用方传入的原始字符串（一字不改）。
* 同一字段若文本中出现多个不同工艺/材料关键词，按**最先出现**者解析并降低置信度，
  同时写进 ``rationale`` 提醒复核。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from ais.prompt_eng.schema import (
    ENVIRONMENT_LABELS,
    FIELD_LABELS,
    JOIN_LABELS,
    MATERIAL_LABELS,
    PROCESS_LABELS,
)

__all__ = ["extract_requirement", "parse_count", "normalized_text"]

# --------------------------------------------------------------------------- #
# 预处理与通用模式
# --------------------------------------------------------------------------- #
_CN_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}

_NUM = r"\d+(?:\.\d+)?"
_CNT = r"(?:\d+|[一二两三四五六七八九十]+)"

# 连接词：允许「壁厚改成 4 mm」「公差控制在 ±0.05 mm」「壁厚 4 mm」等说法；
# 只允许连接词与比较符号，绝不跨过其他名词去抢后面的数字。
_CONN = (
    r"(?:\s*(?:"
    r"改成|改为|设为|设置为|调整到|调整为|调整至|控制在|换成|换为|改到|改小到|改大到|"
    r"要求为|要求|不低于|不小于|不超过|不大于|至少|最小为|最大为|最小|最大|"
    r"为|是|约|大约|约等于|到|至|"
    r"≥|≤|>=|<=|>|<|:|=|：|"
    r"\bto\b|\bas\b|\bis\b|\bset\s+to\b"
    r"))*\s*"
)

_MM_UNIT = r"(?:mm|毫米|cm|厘米)"
_TOL_UNIT = r"(?:mm|毫米|μm|um|µm|微米)"
_WEIGHT_UNIT = r"(?:kN|千牛|公斤|千克|kg|KG|Kg|克|g|N)"
_PRESS_UNIT = r"(?:MPa|mpa|Mpa|千帕|kPa|KPa|bar|Bar|巴)"
_MASS_UNIT = r"(?:kg|KG|Kg|公斤|千克|g|克)"

_FLAGS = re.IGNORECASE


def normalized_text(text: str) -> str:
    """NFKC 规范化（只用于匹配；原文另存，不受影响）。"""
    return unicodedata.normalize("NFKC", text)


def parse_count(token: str) -> int:
    """解析阿拉伯数字或简单中文数字（一 … 九十九）。"""
    token = (token or "").strip()
    if token.isdigit():
        return int(token)
    if "十" in token:
        left, _, right = token.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    if token in _CN_DIGITS:
        return _CN_DIGITS[token]
    raise ValueError(f"无法解析数量：{token!r}")


def _round6(v: float) -> float:
    out = round(float(v), 6)
    return 0.0 if out == -0.0 else out


def _ev(m: re.Match[str]) -> str:
    return " ".join(m.group(0).split())[:80]


class _Collector:
    """收集抽取命中：同一字段只保留一次（先到先得），并记录 rationale 备注。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.values: dict[str, Any] = {}
        self.provenance: dict[str, dict[str, Any]] = {}
        self.rationale: list[str] = []
        self.missing_length_unit: bool = False

    def put(
        self,
        field: str,
        value: Any,
        evidence: str,
        confidence: float,
        *,
        reason: str | None = None,
        note: str | None = None,
        unit_missing: bool = False,
    ) -> None:
        if field in self.values:
            return
        if unit_missing:
            self.missing_length_unit = True
        prov: dict[str, Any] = {
            "source": "user",
            "confidence": round(float(confidence), 4),
            "evidence": evidence,
        }
        if reason:
            prov["reason"] = reason
        self.values[field] = value
        self.provenance[field] = prov
        label = FIELD_LABELS.get(field, field)
        if note:
            self.rationale.append(note)
        else:
            self.rationale.append(f"识别字段「{label}」= {_fmt_value(field, value)}（原文「{evidence}」）")


def _fmt_value(field: str, value: Any) -> str:
    from ais.prompt_eng.schema import FIELD_UNITS

    if isinstance(value, bool):
        return "是" if value else "否"
    if field == "process":
        return PROCESS_LABELS.get(value, str(value))
    if field == "material":
        return MATERIAL_LABELS.get(value, str(value))
    if field == "permanent_join":
        return JOIN_LABELS.get(value, str(value))
    if field == "environment":
        return ENVIRONMENT_LABELS.get(value, str(value))
    unit = FIELD_UNITS.get(field)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:g} {unit}" if unit else f"{value:g}"
    return str(value)


def _earliest(text: str, specs: list[tuple[Any, re.Pattern[str], float]]) -> tuple[re.Match[str], Any, float] | None:
    """在多个 (value, pattern, confidence) 中取起始位置最早者（并列取列表靠前者）。"""
    best: tuple[int, int, re.Match[str], Any, float] | None = None
    for idx, (value, pat, conf) in enumerate(specs):
        m = pat.search(text)
        if not m:
            continue
        key = (m.start(), idx)
        if best is None or key < (best[0], best[1]):
            best = (m.start(), idx, m, value, conf)
    if best is None:
        return None
    return best[2], best[3], best[4]


def _compile(specs: list[tuple[Any, str, float]]) -> list[tuple[Any, re.Pattern[str], float]]:
    return [(value, re.compile(pat, _FLAGS), float(conf)) for value, pat, conf in specs]


# --------------------------------------------------------------------------- #
# 枚举类抽取：工艺 / 材料 / 连接方式 / 使用环境
# --------------------------------------------------------------------------- #
_PROCESS_SPECS = _compile(
    [
        ("cnc_milling", r"(?<![A-Za-z])CNC(?![A-Za-z])(?:加工|铣削|机加)?", 1.0),
        ("cnc_milling", r"数控(?:加工|铣削)?|机加工|铣削", 1.0),
        ("fdm_3d_print", r"(?<![A-Za-z])FDM(?![A-Za-z])|熔融沉积", 1.0),
        ("fdm_3d_print", r"3\s*[Dd]\s*打印", 1.0),
        ("fdm_3d_print", r"打印", 0.85),
        ("sheet_metal", r"钣金|折弯件|折弯", 0.95),
        ("injection_molding", r"注塑(?:成型)?", 1.0),
    ]
)

_MATERIAL_SPECS = _compile(
    [
        ("aluminum_6061_t6", r"(?<![\d.])6061(?![\d])", 0.98),
        ("aluminum_6061_t6", r"铝合金|铝材|铝板|铝件", 0.9),
        ("aluminum_6061_t6", r"铝", 0.8),
        ("steel_304", r"(?<![\d.])304(?![\d])|不锈钢|SUS\s*304", 0.95),
        ("steel_q235", r"Q235|碳素钢|碳钢", 0.95),
        ("brass_c360", r"C360|黄铜", 0.95),
        ("titanium_gr5", r"TC4|Ti-?6Al-?4V|(?<![A-Za-z])Gr5(?![A-Za-z])|钛合金", 0.95),
        ("titanium_gr5", r"钛", 0.8),
        ("pla", r"(?<![A-Za-z])PLA\+?(?![A-Za-z])|聚乳酸", 0.98),
        ("petg", r"(?<![A-Za-z])PETG(?![A-Za-z])", 0.98),
        ("abs", r"(?<![A-Za-z])ABS(?![A-Za-z])", 0.98),
        ("nylon_pa12", r"(?<![A-Za-z])PA-?12(?![A-Za-z])|(?<![A-Za-z])Nylon(?![A-Za-z])|尼龙", 0.95),
    ]
)

_JOIN_SPECS = _compile(
    [
        ("welded", r"(?:永久)?焊接|焊死|焊在一起|(?<![A-Za-z])welded?(?![A-Za-z])", 1.0),
        ("integral", r"一体成型|一体打印|整体成型|一体化成型|一体式|(?<![A-Za-z])integral(?![A-Za-z])|monolithic", 1.0),
        ("bonded", r"粘接|胶粘|粘合|粘死|(?<![A-Za-z])bonded(?![A-Za-z])|adhesive", 0.95),
    ]
)

_ENV_SPECS = _compile(
    [
        ("indoor_general", r"室内", 0.9),
        ("outdoor_general", r"户外|室外", 0.9),
        ("wet", r"潮湿|涉水|水下|浴室|淋雨", 0.9),
        ("high_temp", r"高温", 0.9),
        ("corrosive", r"腐蚀|酸碱|化学溶剂", 0.9),
    ]
)


def _extract_enum(text: str, specs: list[tuple[Any, re.Pattern[str], float]], field: str, col: _Collector) -> None:
    hits: list[tuple[int, int, re.Match[str], Any, float]] = []
    for idx, (value, pat, conf) in enumerate(specs):
        m = pat.search(text)
        if m:
            hits.append((m.start(), idx, m, value, conf))
    if not hits:
        return
    hits.sort(key=lambda t: (t[0], t[1]))
    start, _idx, m, value, conf = hits[0]
    distinct = []
    for h in hits:
        if h[3] not in distinct:
            distinct.append(h[3])
    # 同义词（如 CNC 加工 + 铣削）都映射同一值不算多值冲突
    conf_adj = conf
    reason = None
    note = None
    if len(distinct) > 1:
        conf_adj = min(conf, 0.75)
        others = "、".join(str(v) for v in distinct if v != value)
        reason = f"原文同时出现多个{field}相关关键词（{value} / {others}），按最先出现者解析"
        note = f"⚠️ 原文同时出现多个{field}相关关键词，按最先出现的「{value}」解析（置信度下调，建议复核）"
    col.put(field, value, _ev(m), conf_adj, reason=reason, note=note)


# --------------------------------------------------------------------------- #
# 数值类抽取
# --------------------------------------------------------------------------- #
def _conv_length(num: float, unit: str | None) -> tuple[float, str | None, bool]:
    """返回 (mm 值, note, unit_missing)。"""
    if not unit:
        return _round6(num), None, True
    u = unit.lower()
    if u in ("cm", "厘米"):
        v = _round6(num * 10.0)
        return v, f"单位换算：{num:g} {unit} → {v:g} mm", False
    return _round6(num), None, False


def _extract_wall(text: str, col: _Collector) -> None:
    specs = [
        (
            rf"(?:壁厚|侧壁厚|壳壁厚|壳体壁厚)\s*{_CONN}(?:约|大约)?\s*(?:≥|≤|>=|<=|>|<)?\s*(?P<num>{_NUM})\s*(?P<unit>{_MM_UNIT})?",
            1.0,
            None,
        ),
        (
            rf"(?P<num>{_NUM})\s*(?P<unit>{_MM_UNIT})\s*(?:的)?\s*(?:壁厚|侧壁厚|壳壁厚)",
            1.0,
            None,
        ),
        (
            rf"(?<!板)厚度\s*{_CONN}(?:约|大约)?\s*(?:≥|≤|>=|<=|>|<)?\s*(?P<num>{_NUM})\s*(?P<unit>{_MM_UNIT})?",
            0.8,
            "原文使用泛称「厚度」，按壁厚解析（待确认是否指板厚）",
        ),
        (
            rf"wall\s*thickness\s*{_CONN}(?:about|approx\.?)?\s*(?:≥|≤|>=|<=|>|<)?\s*(?P<num>{_NUM})\s*(?P<unit>mm|cm)?",
            1.0,
            None,
        ),
    ]
    best = None
    for idx, (pat, conf, reason) in enumerate(specs):
        m = re.search(pat, text, _FLAGS)
        if m and (best is None or (m.start(), idx) < (best[0], best[1])):
            best = (m.start(), idx, m, conf, reason)
    if not best:
        return
    _s, _i, m, conf, reason = best
    num = float(m.group("num"))
    unit = m.group("unit")
    v, note, missing = _conv_length(num, unit)
    if note:
        conf = min(conf, 0.9)
    col.put("wall_thickness_mm", v, _ev(m), conf, reason=reason, note=note, unit_missing=missing)


def _extract_tolerance(text: str, col: _Collector) -> None:
    specs = [
        (
            rf"(?:公差|精度|误差|允许偏差|尺寸公差|tolerance)\s*{_CONN}(?:约|大约)?\s*[±+\-]?\s*(?P<num>{_NUM})\s*(?P<unit>{_TOL_UNIT})?",
            1.0,
            False,
        ),
        (
            rf"[±]\s*(?P<num>{_NUM})\s*(?P<unit>{_TOL_UNIT})?",
            0.98,
            False,
        ),
        (
            rf"(?:\+|-)\s*(?P<num>{_NUM})\s*(?P<unit>mm|毫米)\s*(?:的)?\s*(?:公差)",
            0.95,
            False,
        ),
    ]
    best = None
    for idx, (pat, conf, _unused) in enumerate(specs):
        m = re.search(pat, text, _FLAGS)
        if m and (best is None or (m.start(), idx) < (best[0], best[1])):
            best = (m.start(), idx, m, conf)
    if not best:
        return
    _s, _i, m, conf = best
    num = float(m.group("num"))
    unit = m.group("unit")
    note = None
    missing = False
    if unit is None:
        v = _round6(num)
        missing = True
    elif unit.lower() in ("μm", "um", "µm", "微米"):
        v = _round6(num / 1000.0)
        note = f"单位换算：{num:g} {unit} → {v:g} mm"
        conf = min(conf, 0.9)
    else:
        v = _round6(num)
    col.put("tolerance_mm", v, _ev(m), conf, note=note, unit_missing=missing)


def _extract_plate(text: str, col: _Collector) -> None:
    pat = rf"(?:板厚|板材厚度|底板厚度|顶板厚度|板厚度|plate\s*thickness)\s*{_CONN}(?:约|大约)?\s*(?P<num>{_NUM})\s*(?P<unit>{_MM_UNIT})?"
    m = re.search(pat, text, _FLAGS)
    if not m:
        return
    v, note, missing = _conv_length(float(m.group("num")), m.group("unit"))
    col.put("plate_thickness_mm", v, _ev(m), 0.9 if note else 1.0, note=note, unit_missing=missing)


def _extract_hole(text: str, col: _Collector) -> None:
    specs = [
        (
            rf"(?:孔径|(?<!内)孔直径|小孔直径|钻孔直径|孔内径)\s*{_CONN}(?:约|大约)?\s*(?:Ø|Φ|φ|ø|d\s*=\s*)?\s*(?P<num>{_NUM})\s*(?P<unit>{_MM_UNIT})?",
            1.0,
            None,
        ),
        (
            rf"(?:Ø|Φ|φ|ø)\s*(?P<num>{_NUM})\s*(?P<unit>{_MM_UNIT})?\s*(?:的)?\s*(?:小)?孔",
            0.95,
            None,
        ),
        (
            rf"(?<![A-Za-z])M\s*(?P<num>\d+(?:\.\d+)?)\s*(?:的)?\s*(?:螺纹)?(?:安装孔|固定孔|螺孔|螺丝孔|螺纹孔|孔)",
            0.9,
            "原文为 M 螺纹规格，按公称直径近似作为孔径解析",
        ),
    ]
    best = None
    for idx, (pat, conf, reason) in enumerate(specs):
        m = re.search(pat, text, _FLAGS)
        if m and (best is None or (m.start(), idx) < (best[0], best[1])):
            best = (m.start(), idx, m, conf, reason)
    if not best:
        return
    _s, _i, m, conf, reason = best
    v, note, missing = _conv_length(float(m.group("num")), m.group("unit"))
    col.put("hole_diameter_mm", v, _ev(m), conf, reason=reason, note=note, unit_missing=missing)


def _extract_diameters(text: str, col: _Collector) -> None:
    for field, kw in (
        ("outer_diameter_mm", r"外径|外圆直径|(?<![A-Za-z])OD(?![A-Za-z])|outer\s*diameter"),
        ("inner_diameter_mm", r"内径|内孔直径|内圆直径|(?<![A-Za-z])ID(?![A-Za-z])|inner\s*diameter"),
    ):
        pat = rf"(?:{kw})\s*{_CONN}(?:约|大约)?\s*(?:Ø|Φ|φ|ø)?\s*(?P<num>{_NUM})\s*(?P<unit>{_MM_UNIT})?"
        m = re.search(pat, text, _FLAGS)
        if not m:
            continue
        v, note, missing = _conv_length(float(m.group("num")), m.group("unit"))
        col.put(field, v, _ev(m), 0.9 if note else 1.0, note=note, unit_missing=missing)


def _extract_load(text: str, col: _Collector) -> None:
    pat = (
        rf"(?:承重|承载|载荷|负载|负重|(?<![A-Za-z])load(?![A-Za-z]))\s*{_CONN}(?:约|大约)?\s*"
        rf"(?:≥|≤|>=|<=|>|<)?\s*(?P<num>{_NUM})\s*(?P<unit>{_WEIGHT_UNIT})"
    )
    m = re.search(pat, text, _FLAGS)
    if not m:
        return
    num = float(m.group("num"))
    unit_raw = m.group("unit")
    unit = unit_raw.lower()
    note = None
    conf = 1.0
    if unit_raw == "kN" or unit_raw == "千牛":
        v = _round6(num * 1000.0 / 9.80665)
        note = f"单位换算：{num:g} {unit_raw} → {v:g} kgf（按 g = 9.80665 m/s²）"
        conf = 0.9
    elif unit_raw == "N":
        v = _round6(num / 9.80665)
        note = f"单位换算：{num:g} {unit_raw} → {v:g} kgf（按 g = 9.80665 m/s²）"
        conf = 0.9
    elif unit in ("g", "克"):
        v = _round6(num / 1000.0)
        note = f"单位换算：{num:g} {unit_raw} → {v:g} kg"
        conf = 0.9
    else:
        v = _round6(num)
    col.put("load_kg", v, _ev(m), conf, note=note)


def _extract_pressure(text: str, col: _Collector) -> None:
    pat = (
        rf"(?:压力|耐压|工作压力|水压|气压|(?<![A-Za-z])pressure(?![A-Za-z]))\s*{_CONN}(?:约|大约)?\s*"
        rf"(?:≥|≤|>=|<=|>|<)?\s*(?P<num>{_NUM})\s*(?P<unit>{_PRESS_UNIT})"
    )
    m = re.search(pat, text, _FLAGS)
    if not m:
        return
    num = float(m.group("num"))
    unit_raw = m.group("unit")
    unit = unit_raw.lower()
    if unit in ("bar", "巴"):
        v = _round6(num / 10.0)
        note = f"单位换算：{num:g} {unit_raw} → {v:g} MPa"
        conf = 0.9
    elif unit in ("kpa", "千帕"):
        v = _round6(num / 1000.0)
        note = f"单位换算：{num:g} {unit_raw} → {v:g} MPa"
        conf = 0.9
    else:
        v = _round6(num)
        note = None
        conf = 1.0
    col.put("pressure_mpa", v, _ev(m), conf, note=note)


def _extract_weight_target(text: str, col: _Collector) -> None:
    pat = (
        rf"(?:重量目标|重量|质量|自重|(?<![A-Za-z])weight(?![A-Za-z]))\s*{_CONN}"
        rf"(?:≤|<=|不超过|小于|低于|控制在|约)?\s*(?P<num>{_NUM})\s*(?P<unit>{_MASS_UNIT})"
    )
    m = re.search(pat, text, _FLAGS)
    if not m:
        return
    num = float(m.group("num"))
    unit_raw = m.group("unit")
    if unit_raw.lower() in ("kg", "公斤", "千克"):
        v = _round6(num * 1000.0)
        note = f"单位换算：{num:g} {unit_raw} → {v:g} g"
        conf = 0.9
    else:
        v = _round6(num)
        note = None
        conf = 1.0
    col.put("weight_target_g", v, _ev(m), conf, note=note)


def _extract_cost(text: str, col: _Collector) -> None:
    pat = (
        rf"(?:目标成本|成本|预算|单价|价格|售价|(?<![A-Za-z])cost(?![A-Za-z])|(?<![A-Za-z])budget(?![A-Za-z]))\s*{_CONN}"
        rf"(?:≤|<=|不超过|控制在|低于|小于|不到|约)?\s*(?:¥|￥)?\s*(?P<num>{_NUM})"
        rf"\s*(?P<unit>元|块钱|块|CNY|RMB|¥)?"
        rf"(?!(?:\s*(?:mm|毫米|cm|厘米|MPa|bar|kg|公斤|千克|g|克|件|个)))"
    )
    m = re.search(pat, text, _FLAGS)
    if not m:
        return
    v = _round6(float(m.group("num")))
    unit = m.group("unit")
    if unit:
        col.put("cost_target_cny", v, _ev(m), 1.0)
    else:
        col.put(
            "cost_target_cny",
            v,
            _ev(m),
            0.9,
            reason="原文未写货币单位，按人民币元（CNY）解析",
            note=f"未写货币单位：「{_ev(m)}」按人民币元处理（假设）",
        )


def _extract_batch(text: str, col: _Collector) -> None:
    pat = re.compile(
        rf"(?:批量|数量|生产数量|一次做|一次要|(?<![A-Za-z])batch(?:\s*size)?(?![A-Za-z])|(?<![A-Za-z])quantity(?![A-Za-z]))\s*{_CONN}"
        rf"(?P<cnt>\d+)\s*(?:件|个|套|只|pcs)?",
        _FLAGS,
    )
    for m in pat.finditer(text):
        before = text[max(0, m.start() - 6) : m.start()]
        if any(tok in before for tok in ("孔", "开口", "出线", "穿线")):
            continue  # 「安装孔数量 2」不是批量
        try:
            cnt = parse_count(m.group("cnt"))
        except ValueError:
            continue
        if cnt < 1:
            continue
        col.put("batch_size", int(cnt), _ev(m), 1.0)
        return


def _extract_counts(text: str, col: _Collector) -> None:
    # 安装孔数量
    neg = re.search(r"(?:无|没有|不带|不需要|取消)\s*(?:任何)?\s*(?:安装孔|固定孔|螺栓孔|螺丝孔)", text, _FLAGS)
    count1 = re.search(
        rf"(?P<cnt>{_CNT})\s*个?\s*(?:M\d+(?:\.\d+)?\s*)?(?:安装孔|固定孔|螺栓孔|螺丝孔|螺纹孔)", text, _FLAGS
    )
    count2 = re.search(
        rf"(?:安装孔|固定孔|螺栓孔|螺丝孔|螺纹孔)\s*(?:数量|个数)?\s*(?:为|是|有|:|：)?\s*(?P<cnt>{_CNT})\s*个?",
        text,
        _FLAGS,
    )
    if neg:
        col.put("mounting_holes", 0, _ev(neg), 0.95)
    elif count1 or count2:
        m = count1 or count2
        try:
            cnt = parse_count(m.group("cnt"))
        except ValueError:
            cnt = None
        if cnt is not None:
            col.put("mounting_holes", int(cnt), _ev(m), 0.95)

    # 外壳开口数量
    neg2 = re.search(r"(?:无|没有|不带)\s*(?:任何)?\s*(?:开口|出线孔|穿线孔|散热口)|全封闭|封闭外壳|封闭式", text, _FLAGS)
    cnt_open = re.search(rf"(?P<cnt>{_CNT})\s*个?\s*(?:开口|出线孔|穿线孔|散热口)", text, _FLAGS)
    has_open = re.search(r"(?:有|带有?|留有?|开了?)\s*(?:开口|出线孔|穿线孔|散热口)", text, _FLAGS)
    if neg2:
        col.put("enclosure_openings", 0, _ev(neg2), 0.95)
    elif cnt_open:
        try:
            cnt = parse_count(cnt_open.group("cnt"))
        except ValueError:
            cnt = 1
        col.put("enclosure_openings", int(cnt), _ev(cnt_open), 0.95)
    elif has_open:
        col.put("enclosure_openings", 1, _ev(has_open), 0.85, reason="原文只说有开口未给数量，按 1 处解析（待确认）")


def _extract_booleans(text: str, col: _Collector) -> None:
    # 防水
    if re.search(r"(?:不|无需|不用|不需要|非|无)\s*(?:要求)?\s*(?:防水|密封防水)", text, _FLAGS):
        m = re.search(r"(?:不|无需|不用|不需要|非|无)\s*(?:要求)?\s*(?:防水|密封防水)", text, _FLAGS)
        col.put("waterproof", False, _ev(m), 1.0)
    else:
        m = re.search(r"密封防水|防水|防泼水|(?<![A-Za-z])IP\s*\d{2}(?![0-9])", text, _FLAGS)
        if m:
            col.put("waterproof", True, _ev(m), 1.0)

    # 密封槽（先判否定）
    neg = re.search(r"(?:无|没有|不带|不要|不设|未设计|不含|缺少)\s*(?:密封槽|密封圈槽|O\s*圈槽|密封沟槽)", text, _FLAGS)
    if neg:
        col.put("seal_groove", False, _ev(neg), 0.95)
    else:
        pos = re.search(r"(?:密封槽|密封圈槽|O\s*圈槽|密封沟槽)", text, _FLAGS)
        if pos and not re.search(r"(?:无|没有|不带)\s*(?:密封槽|密封圈槽)", _ev(pos)):
            col.put("seal_groove", True, _ev(pos), 1.0)

    # 可拆卸（先判否定）
    neg = re.search(r"(?:不可|不能|无法)\s*(?:拆卸|拆装|拆)|(?:不需要|不要求|无需)\s*可?(?:拆卸|拆装|拆)", text, _FLAGS)
    if neg:
        col.put("removable", False, _ev(neg), 1.0)
    else:
        pos = re.search(r"可拆卸|可拆装|可拆|能拆下?|拆卸式|(?<![A-Za-z])removable(?![A-Za-z])|(?<![A-Za-z])detachable(?![A-Za-z])", text, _FLAGS)
        if pos and not any(tok in _ev(pos) for tok in ("不可", "不能", "无需", "不需要")):
            col.put("removable", True, _ev(pos), 1.0)


_PART_SUFFIXES = (
    "安装支架",
    "支架",
    "外壳",
    "壳体",
    "上盖",
    "底盖",
    "盖板",
    "安装板",
    "底板",
    "连接板",
    "固定板",
    "法兰",
    "轴套",
    "衬套",
    "底座",
    "接线盒",
    "盒体",
    "接头",
    "夹具",
    "卡扣",
    "垫片",
    "垫块",
    "滑块",
    "盖",
)
_PART_STRIP_PREFIXES = (
    "铝合金",
    "不锈钢",
    "碳素钢",
    "碳钢",
    "钛合金",
    "黄铜",
    "尼龙",
    "塑料",
    "金属",
    "设计",
    "制作",
    "打印",
    "加工",
    "做",
    "一个",
    "一款",
    "这款",
    "这个",
    "零件",
    "的",
)
_PART_SUFFIX_RE = "|".join(sorted(_PART_SUFFIXES, key=len, reverse=True))


def _extract_part_name(text: str, col: _Collector) -> None:
    explicit = re.search(r"(?:零件名称|零件名|名称)\s*(?:为|是|:|：)?\s*([A-Za-z0-9\u4e00-\u9fa5_\-]{1,30})", text, _FLAGS)
    if explicit:
        col.put("part_name", explicit.group(1).strip(), _ev(explicit), 0.95)
        return
    m = re.search(rf"([\u4e00-\u9fa5]{{0,6}}(?:{_PART_SUFFIX_RE}))", text, _FLAGS)
    if not m:
        return
    name = m.group(1)
    changed = True
    while changed:
        changed = False
        for pref in _PART_STRIP_PREFIXES:
            if name.startswith(pref) and len(name) > len(pref):
                name = name[len(pref) :]
                changed = True
                break
    name = name.strip("的")
    if not name:
        name = m.group(1)
    if len(name) > 30:
        name = name[-30:]
    col.put("part_name", name, _ev(m), 0.85)


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #
def extract_requirement(raw_text: str) -> dict[str, Any]:
    """从自然语言需求文本中抽取结构化字段（只返回文本明确出现的字段）。

    返回::

        {
          "values": {field: value, ...},
          "provenance": {field: {"source": "user", "confidence": float, "evidence": str, ...}},
          "rationale": [str, ...],
          "missing_length_unit": bool,
        }
    """
    text = normalized_text(raw_text if isinstance(raw_text, str) else "")
    col = _Collector(text)

    _extract_part_name(text, col)
    _extract_enum(text, _PROCESS_SPECS, "process", col)
    _extract_enum(text, _MATERIAL_SPECS, "material", col)
    _extract_enum(text, _ENV_SPECS, "environment", col)
    _extract_wall(text, col)
    _extract_tolerance(text, col)
    _extract_plate(text, col)
    _extract_hole(text, col)
    _extract_diameters(text, col)
    _extract_load(text, col)
    _extract_pressure(text, col)
    _extract_booleans(text, col)
    _extract_counts(text, col)
    _extract_enum(text, _JOIN_SPECS, "permanent_join", col)
    _extract_weight_target(text, col)
    _extract_cost(text, col)
    _extract_batch(text, col)

    return {
        "values": col.values,
        "provenance": col.provenance,
        "rationale": col.rationale,
        "missing_length_unit": bool(col.missing_length_unit),
    }
