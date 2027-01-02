"""选项 B 第七棒：1D 公差尺寸链栈分析（Worst-Case 极值法 + RSS 统计法）。

纯数学模块（仅 Python stdlib：``math`` / ``dataclasses`` / ``typing``），零外部依赖、零网络。
本模块只做**尺寸链公差叠加计算**与 **ISO 286 常用孔轴配合参考表查询**，不读取/修改任何
CAD 几何；与真实装配体几何的联动示例见 :mod:`ais.assembly.demo_pipeline`。

数学口径（全部显式输出，绝不偷换）：

1. **非对称公差对称化换算（保留偏心偏移）**
   - ``mid_i  = nominal_i + (plus_i - minus_i) / 2``（公差带中值）
   - ``half_i = (plus_i + minus_i) / 2``（半带宽，mm）
   - ``plus_tol_mm`` / ``minus_tol_mm`` 是**非负幅值**（mm）：上偏差 = ``+plus_tol_mm``，
     下偏差 = ``-minus_tol_mm``。负幅值 → ``NEGATIVE_TOLERANCE``；两幅值同为 0（零容差）→
     ``ZERO_TOLERANCE``。单边公差（如 H7 孔 ``+0.021 / 0``）同样合法。
   - 非对称公差带的中值 ``mid_i`` 相对名义尺寸存在偏心
     ``eccentric_offset = wc_mid - nominal_gap``，**本模块全程保留该偏移**，不把它抹成 0。

2. **Worst-Case（极值法 / 最坏情况）**
   - ``nominal_gap = Σ sign_i · nominal_i``
   - ``wc_mid = Σ sign_i · mid_i``
   - ``wc_tol = Σ half_i``（各尺寸同时取极限）
   - ``wc_min = wc_mid - wc_tol``，``wc_max = wc_mid + wc_tol``
   - 与直接极值法等价：``wc_min = Σ_{sign=+} (nom_i - minus_i) - Σ_{sign=-} (nom_i + plus_i)``，
     ``wc_max = Σ_{sign=+} (nom_i + plus_i) - Σ_{sign=-} (nom_i - minus_i)``。

3. **RSS（平方根和 / 统计法）**
   - 每个尺寸标准差 ``σ_i = half_i × k_i``；``σ_stack = sqrt(Σ σ_i²)``；
     ``rss_tol = sigma_level × σ_stack``；RSS 带以 ``wc_mid`` 为中心：
     ``rss_min = wc_mid - rss_tol``，``rss_max = wc_mid + rss_tol``。
   - 分布系数 ``k_i``：
       * ``normal``：``k_i = 1 / (sigma_level × cpk_i)``（cpk 默认 1.0 时即 ``1/sigma_level``，
         此时全部为 normal+cpk=1 的尺寸链严格退化为 ``rss_tol = sqrt(Σ half_i²)``）；
       * ``uniform``：``k_i = 1 / sqrt(3)``（半宽 ``half_i`` 的均匀分布 σ = half/√3；cpk 不适用、被忽略）；
       * ``custom``：无通用统计系数，按正态等效处理 ``k_i = 1 / (sigma_level × cpk_i)``，
         以用户提供的 cpk 表达工艺能力（输出中显式标注 custom 处理方式）。
   - 所有假设逐条写入结果 ``assumptions`` 字段；不假设分布等价时绝不悄悄混用。

4. **贡献度分解**
   - WC 贡献度 ``= half_i / Σ half_j × 100%``；
   - RSS 贡献度 ``= σ_i² / Σ σ_j² × 100%``（方差占比）；
   - 两组百分比合计严格 = 100.0%（输出 ``contribution_totals_pct``）。

5. **目标间隙判定（传入 target_min_mm / target_max_mm 时）**
   - ``wc_pass`` / ``rss_pass``：区间整体落在规格内（含边界，浮点判定容差 1e-12 mm）；
   - ``margin_mm``：实算余量（下侧 = 下限 - 区间下界；上侧 = 区间上界 - 上限；
     单边规格只算给出的那一侧；负值表示越界量）；
   - ``estimated_out_of_spec_ppm``：**基于独立正态假设的统计参考估算**，用 ``math.erfc`` 计算
     ``P_out = Φ((t_min − μ)/σ) + (1 − Φ((t_max − μ)/σ))``，其中 ``μ = wc_mid``、``σ = σ_stack``，
     再乘 1e6；仅给出单边规格时只算该侧尾部；``uniform`` 分布实际有界，正态近似会高估其尾部，
     已在 ``assumptions`` 中注明。

6. **ISO 286 常用孔轴配合查询表**
   - 仅收录 5 种常用配合（``H7/g6``、``H7/h6``、``H7/k6``、``H7/p6``、``H8/f7``）× 3 个典型
     轴径段（over 10 up to 18 / over 18 up to 30 / over 30 up to 50 mm），每条显式带
     ``source_note = "ISO 286 公开常用参考值，离线整理未联网复核"``。
   - 数值单位为 µm（偏差/间隙）并同时给出 mm 换算；``clearance_min_um = hole_ei − shaft_es``，
     ``clearance_max_um = hole_es − shaft_ei``（负值代表过盈）。

错误一律结构化：:class:`ToleranceInputError`（``code`` / ``message`` / ``field`` / ``index``），
绝不对非法输入静默夹值或返回 NaN。
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = "1.0"
TOLERANCE_MODULE = "tolerance_stack"
ISO_FITS_MODULE = "iso_286_fits"

SIGMA_LEVEL_DEFAULT = 3.0
DEFAULT_CPK = 1.0
DISTRIBUTIONS: tuple[str, ...] = ("normal", "uniform", "custom")
VALID_SIGNS: tuple[int, ...] = (1, -1)
EPS = 1e-12

PPM_BASIS = "基于独立正态假设的统计参考估算"
PPM_METHOD = (
    "正态近似：P_out = Φ((target_min − μ)/σ) + (1 − Φ((target_max − μ)/σ))，"
    "μ = wc_mid_mm，σ = sigma_stack_mm，Φ 用 math.erfc 实现，再 ×1e6"
)

DISCLAIMER = (
    "本文件为纯数学公差尺寸链参考计算：Worst-Case 为极值法包络，RSS 为独立随机变量统计叠加；"
    "estimated_out_of_spec_ppm 为「基于独立正态假设的统计参考估算」，非保证值、不构成合格率承诺；"
    "实际设计须结合工艺实测分布与正式标准原文。"
)

ISO_286_SOURCE_NOTE = "ISO 286 公开常用参考值，离线整理未联网复核"
ISO_286_STANDARD = "ISO 286-1 / ISO 286-2（尺寸公差与配合）"
ISO_286_DISCLAIMER = (
    "ISO 286 常用配合参考表只收录少量典型配合与轴径段，数值为离线整理的公开常用参考值、"
    "未联网复核标准原文；正式设计/检验请以 ISO 286 标准原文或现行 GB/T 1800 为准。"
)

_ALLOWED_DIMENSION_FIELDS = frozenset(
    {"name", "nominal_mm", "plus_tol_mm", "minus_tol_mm", "sign", "distribution", "cpk"}
)


# --------------------------------------------------------------------------- #
# 结构化错误
# --------------------------------------------------------------------------- #
class ToleranceInputError(ValueError):
    """结构化公差输入错误（绝不静默修数）。

    ``code`` 稳定取值：``EMPTY_DIMENSIONS`` / ``INVALID_DIMENSION`` / ``INVALID_DIMENSION_TYPE`` /
    ``MISSING_FIELD`` / ``UNKNOWN_FIELD`` / ``EMPTY_NAME`` / ``INVALID_NAME`` /
    ``DUPLICATE_NAME`` / ``INVALID_NUMBER`` / ``NEGATIVE_TOLERANCE`` / ``ZERO_TOLERANCE`` /
    ``INVALID_SIGN`` / ``INVALID_DISTRIBUTION`` / ``INVALID_CPK`` / ``INVALID_SIGMA_LEVEL`` /
    ``INVALID_TARGET`` / ``INVALID_TARGET_RANGE`` / ``INVALID_DIAMETER`` /
    ``UNKNOWN_FIT`` / ``DIAMETER_OUT_OF_RANGE``。
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        field: str | None = None,
        index: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field
        self.index = index

    def with_index(self, index: int) -> "ToleranceInputError":
        return ToleranceInputError(self.code, self.message, field=self.field, index=index)

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.field is not None:
            err["field"] = self.field
        if self.index is not None:
            err["index"] = self.index
        return {"ok": False, "error": err}


# --------------------------------------------------------------------------- #
# 字段校验
# --------------------------------------------------------------------------- #
def _short_repr(value: Any, limit: int = 80) -> str:
    try:
        text = repr(value)
    except Exception:  # pragma: no cover - defensive
        text = f"<{type(value).__name__}>"
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _finite_number(value: Any, field: str, *, code: str = "INVALID_NUMBER") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ToleranceInputError(
            code,
            f"{field} 必须是有限数值（int/float），实际收到 {type(value).__name__}: {_short_repr(value)}",
            field=field,
        )
    v = float(value)
    if not math.isfinite(v):
        raise ToleranceInputError(
            code,
            f"{field} 必须是有限数值（禁止 NaN / inf），实际收到 {_short_repr(value)}",
            field=field,
        )
    return v


def _validate_name(value: Any) -> str:
    if not isinstance(value, str):
        raise ToleranceInputError(
            "INVALID_NAME",
            f"name 必须是非空字符串，实际收到 {type(value).__name__}: {_short_repr(value)}",
            field="name",
        )
    name = value.strip()
    if not name:
        raise ToleranceInputError("EMPTY_NAME", "name 不能为空字符串或纯空白", field="name")
    if len(name) > 200:
        raise ToleranceInputError("INVALID_NAME", f"name 过长（{len(name)} 字符 > 200）", field="name")
    return name


def _validate_sign(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value not in VALID_SIGNS:
        raise ToleranceInputError(
            "INVALID_SIGN",
            f"sign 只能是 +1 或 -1（整数），实际收到 {type(value).__name__}: {_short_repr(value)}",
            field="sign",
        )
    return int(value)


def _validate_distribution(value: Any) -> str:
    if not isinstance(value, str) or value not in DISTRIBUTIONS:
        raise ToleranceInputError(
            "INVALID_DISTRIBUTION",
            f"distribution 只能是 {list(DISTRIBUTIONS)} 之一，实际收到 {_short_repr(value)}",
            field="distribution",
        )
    return value


def _validate_cpk(value: Any) -> float:
    cpk = _finite_number(value, "cpk", code="INVALID_CPK")
    if cpk <= 0.0:
        raise ToleranceInputError("INVALID_CPK", f"cpk 必须 > 0，实际收到 {cpk!r}", field="cpk")
    return cpk


# --------------------------------------------------------------------------- #
# ToleranceDimension
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ToleranceDimension:
    """尺寸链中的单个尺寸。

    Parameters
    ----------
    name:
        非空尺寸名（同一尺寸链内唯一）。
    nominal_mm:
        名义尺寸（mm，有限数）。
    plus_tol_mm:
        上偏差幅值（mm，≥ 0）；上极限偏差 = ``+plus_tol_mm``。
    minus_tol_mm:
        下偏差幅值（mm，≥ 0）；下极限偏差 = ``-minus_tol_mm``（不是带符号偏差）。
    sign:
        该尺寸在尺寸链中的符号：``+1``（增环）或 ``-1``（减环），默认 ``+1``。
    distribution:
        ``"normal"`` / ``"uniform"`` / ``"custom"``，默认 ``"normal"``。
    cpk:
        过程能力指数（仅 normal / custom 使用），有限且 > 0，默认 ``1.0``。

    非法输入在构造时即抛 :class:`ToleranceInputError`（结构化 code/message/field）。
    """

    name: str
    nominal_mm: float
    plus_tol_mm: float
    minus_tol_mm: float
    sign: int = 1
    distribution: str = "normal"
    cpk: float = DEFAULT_CPK

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _validate_name(self.name))
        object.__setattr__(self, "nominal_mm", _finite_number(self.nominal_mm, "nominal_mm"))
        plus = _finite_number(self.plus_tol_mm, "plus_tol_mm", code="INVALID_NUMBER")
        minus = _finite_number(self.minus_tol_mm, "minus_tol_mm", code="INVALID_NUMBER")
        if plus < 0.0:
            raise ToleranceInputError(
                "NEGATIVE_TOLERANCE",
                f"plus_tol_mm 必须 ≥ 0（非负幅值），实际收到 {plus!r}",
                field="plus_tol_mm",
            )
        if minus < 0.0:
            raise ToleranceInputError(
                "NEGATIVE_TOLERANCE",
                f"minus_tol_mm 必须 ≥ 0（非负幅值，下偏差 = -minus_tol_mm），实际收到 {minus!r}",
                field="minus_tol_mm",
            )
        if plus == 0.0 and minus == 0.0:
            raise ToleranceInputError(
                "ZERO_TOLERANCE",
                "plus_tol_mm 与 minus_tol_mm 不能同时为 0（零容差无尺寸链意义）",
                field="plus_tol_mm",
            )
        object.__setattr__(self, "plus_tol_mm", plus)
        object.__setattr__(self, "minus_tol_mm", minus)
        object.__setattr__(self, "sign", _validate_sign(self.sign))
        object.__setattr__(self, "distribution", _validate_distribution(self.distribution))
        object.__setattr__(self, "cpk", _validate_cpk(self.cpk))

    @property
    def mid_mm(self) -> float:
        """公差带中值：``nominal + (plus - minus)/2``（mm）。"""
        return self.nominal_mm + (self.plus_tol_mm - self.minus_tol_mm) / 2.0

    @property
    def half_mm(self) -> float:
        """半带宽：``(plus + minus)/2``（mm，> 0）。"""
        return (self.plus_tol_mm + self.minus_tol_mm) / 2.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "nominal_mm": self.nominal_mm,
            "plus_tol_mm": self.plus_tol_mm,
            "minus_tol_mm": self.minus_tol_mm,
            "sign": self.sign,
            "distribution": self.distribution,
            "cpk": self.cpk,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ToleranceDimension":
        """从 mapping 构建（未知字段/缺字段/类型错误全部结构化报错）。"""
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            raise ToleranceInputError(
                "INVALID_DIMENSION_TYPE",
                f"dimension 必须是对象（mapping）或 ToleranceDimension，实际收到 {type(data).__name__}",
            )
        unknown = sorted(str(k) for k in data.keys() if k not in _ALLOWED_DIMENSION_FIELDS)
        if unknown:
            raise ToleranceInputError(
                "UNKNOWN_FIELD",
                f"未知字段 {unknown}；允许字段：{sorted(_ALLOWED_DIMENSION_FIELDS)}",
                field=unknown[0],
            )
        for req in ("name", "nominal_mm", "plus_tol_mm", "minus_tol_mm"):
            if req not in data:
                raise ToleranceInputError("MISSING_FIELD", f"缺少必填字段 {req!r}", field=req)
        kwargs: dict[str, Any] = {
            "name": data["name"],
            "nominal_mm": data["nominal_mm"],
            "plus_tol_mm": data["plus_tol_mm"],
            "minus_tol_mm": data["minus_tol_mm"],
        }
        if "sign" in data:
            kwargs["sign"] = data["sign"]
        if "distribution" in data:
            kwargs["distribution"] = data["distribution"]
        if "cpk" in data:
            kwargs["cpk"] = data["cpk"]
        return cls(**kwargs)


def normalize_dimensions(dimensions: Any) -> list[ToleranceDimension]:
    """把输入规整为 ``ToleranceDimension`` 列表；任何非法输入抛结构化 ``ToleranceInputError``。"""
    if dimensions is None:
        raise ToleranceInputError("EMPTY_DIMENSIONS", "dimensions 不能为空，至少提供 1 个尺寸")
    if isinstance(dimensions, (str, bytes, Mapping)) or not isinstance(dimensions, Iterable):
        raise ToleranceInputError(
            "INVALID_DIMENSION_TYPE",
            f"dimensions 必须是尺寸列表（list/tuple），实际收到 {type(dimensions).__name__}",
        )
    items = list(dimensions)
    if not items:
        raise ToleranceInputError("EMPTY_DIMENSIONS", "dimensions 不能为空，至少提供 1 个尺寸")
    out: list[ToleranceDimension] = []
    seen: set[str] = set()
    for idx, raw in enumerate(items):
        try:
            d = raw if isinstance(raw, ToleranceDimension) else ToleranceDimension.from_dict(raw)
        except ToleranceInputError as exc:
            raise exc.with_index(idx) from None
        if d.name in seen:
            raise ToleranceInputError(
                "DUPLICATE_NAME", f"尺寸名 {d.name!r} 重复（index={idx}）", field="name", index=idx
            )
        seen.add(d.name)
        out.append(d)
    return out


# --------------------------------------------------------------------------- #
# 统计系数
# --------------------------------------------------------------------------- #
def _sigma_coefficient(distribution: str, cpk: float, sigma_level: float) -> float:
    """σ_i = half_i × k_i 中的系数 k_i。"""
    if distribution == "uniform":
        return 1.0 / math.sqrt(3.0)
    if distribution == "custom":
        return 1.0 / (sigma_level * cpk)
    return 1.0 / (sigma_level * cpk)  # normal


def _distribution_note(distribution: str, cpk: float, sigma_level: float) -> str:
    if distribution == "uniform":
        return "uniform: σ = half / sqrt(3)（cpk 不适用被忽略；均匀分布有界于 ±half）"
    if distribution == "custom":
        return (
            f"custom: 无通用系数，按正态等效 σ = half / (sigma_level × cpk) = half / "
            f"({sigma_level:g} × {cpk:g})"
        )
    return (
        f"normal: σ = half / (sigma_level × cpk) = half / ({sigma_level:g} × {cpk:g})"
    )


# --------------------------------------------------------------------------- #
# 正态尾部概率（math.erfc）
# --------------------------------------------------------------------------- #
_SQRT2 = math.sqrt(2.0)


def normal_cdf(z: float) -> float:
    """标准正态分布函数 Φ(z) = 0.5·erfc(−z/√2)。"""
    return 0.5 * math.erfc(-z / _SQRT2)


def normal_upper_tail(z: float) -> float:
    """标准正态上尾概率 1 − Φ(z) = 0.5·erfc(z/√2)。"""
    return 0.5 * math.erfc(z / _SQRT2)


# --------------------------------------------------------------------------- #
# 主分析函数
# --------------------------------------------------------------------------- #
def _validate_optional_target(value: Any, field: str) -> float | None:
    if value is None:
        return None
    return _finite_number(value, field, code="INVALID_TARGET")


def _validate_sigma_level(value: Any) -> float:
    sigma = _finite_number(value, "sigma_level", code="INVALID_SIGMA_LEVEL")
    if sigma <= 0.0:
        raise ToleranceInputError(
            "INVALID_SIGMA_LEVEL", f"sigma_level 必须 > 0，实际收到 {sigma!r}", field="sigma_level"
        )
    return sigma


def analyze_tolerance_stack(
    dimensions: Sequence[ToleranceDimension | Mapping[str, Any]] | Any,
    target_min_mm: float | None = None,
    target_max_mm: float | None = None,
    sigma_level: float = SIGMA_LEVEL_DEFAULT,
) -> dict[str, Any]:
    """分析一维公差尺寸链（Worst-Case + RSS），可选做目标间隙判定。

    Parameters
    ----------
    dimensions:
        尺寸列表，每项是 :class:`ToleranceDimension` 或含 ``name`` / ``nominal_mm`` /
        ``plus_tol_mm`` / ``minus_tol_mm``（必填）与 ``sign`` / ``distribution`` / ``cpk``（可选）
        的 mapping。空列表、重复名、非法数值/符号/分布/容差一律抛 ``ToleranceInputError``。
    target_min_mm, target_max_mm:
        可选目标间隙下限/上限（闭区间，mm）。任一给出即输出 ``target_check``；两者都给出时
        要求 ``target_min_mm <= target_max_mm``。
    sigma_level:
        RSS 统计带宽度（σ 的倍数），有限且 > 0，默认 3.0。

    Returns
    -------
    dict
        JSON 可序列化结果（见模块文档）；含 ``nominal_gap_mm``、``wc_mid_mm``、``wc_tol_mm``、
        ``wc_min_mm``、``wc_max_mm``、``rss_tol_mm``、``rss_min_mm``、``rss_max_mm``、
        ``dimensions``（逐尺寸中值/半带宽/σ/贡献度 %）、``contribution_totals_pct``、
        ``assumptions``、``target_check`` 以及镜像的 ``wc_pass`` / ``rss_pass`` /
        ``margin_mm`` / ``estimated_out_of_spec_ppm``（无目标时这些镜像字段为 ``None``）。
    """
    dims = normalize_dimensions(dimensions)
    sigma_level_v = _validate_sigma_level(sigma_level)
    t_min = _validate_optional_target(target_min_mm, "target_min_mm")
    t_max = _validate_optional_target(target_max_mm, "target_max_mm")
    if t_min is not None and t_max is not None and t_min > t_max:
        raise ToleranceInputError(
            "INVALID_TARGET_RANGE",
            f"target_min_mm ({t_min!r}) 不能大于 target_max_mm ({t_max!r})",
            field="target_min_mm",
        )

    # ---- pass 1: 中值/半带宽/σ --------------------------------------------
    mids: list[float] = []
    halves: list[float] = []
    sigmas: list[float] = []
    coeffs: list[float] = []
    nominal_gap = 0.0
    wc_mid = 0.0
    wc_tol = 0.0
    for d in dims:
        mid = d.mid_mm
        half = d.half_mm
        k = _sigma_coefficient(d.distribution, d.cpk, sigma_level_v)
        sigma = half * k
        mids.append(mid)
        halves.append(half)
        sigmas.append(sigma)
        coeffs.append(k)
        nominal_gap += d.sign * d.nominal_mm
        wc_mid += d.sign * mid
        wc_tol += half

    var_sum = math.fsum(s * s for s in sigmas)
    sigma_stack = math.sqrt(var_sum)
    rss_tol = sigma_level_v * sigma_stack

    wc_min = wc_mid - wc_tol
    wc_max = wc_mid + wc_tol
    rss_min = wc_mid - rss_tol
    rss_max = wc_mid + rss_tol

    # ---- pass 2: 贡献度（严格归一化到 100%） --------------------------------
    raw_wc = [h / wc_tol for h in halves] if wc_tol > 0.0 else [0.0] * len(dims)
    raw_wc_total = math.fsum(raw_wc)
    raw_rss = [(s * s) / var_sum for s in sigmas] if var_sum > 0.0 else [0.0] * len(dims)
    raw_rss_total = math.fsum(raw_rss)

    dim_rows: list[dict[str, Any]] = []
    wc_pcts: list[float] = []
    rss_pcts: list[float] = []
    for i, d in enumerate(dims):
        wc_pct = (raw_wc[i] / raw_wc_total * 100.0) if raw_wc_total > 0.0 else 0.0
        rss_pct = (raw_rss[i] / raw_rss_total * 100.0) if raw_rss_total > 0.0 else 0.0
        wc_pcts.append(wc_pct)
        rss_pcts.append(rss_pct)
        dim_rows.append(
            {
                **d.to_dict(),
                "mid_mm": mids[i],
                "half_mm": halves[i],
                "signed_nominal_mm": d.sign * d.nominal_mm,
                "signed_mid_mm": d.sign * mids[i],
                "sigma_coefficient": coeffs[i],
                "sigma_mm": sigmas[i],
                "distribution_note": _distribution_note(d.distribution, d.cpk, sigma_level_v),
                "wc_contribution_pct": wc_pct,
                "rss_contribution_pct": rss_pct,
            }
        )
    wc_pct_total = math.fsum(wc_pcts)
    rss_pct_total = math.fsum(rss_pcts)

    # ---- assumptions（显式假设） -------------------------------------------
    has_uniform = any(d.distribution == "uniform" for d in dims)
    has_custom = any(d.distribution == "custom" for d in dims)
    has_cpk_not_1 = any(
        d.distribution != "uniform" and abs(d.cpk - 1.0) > 1e-12 for d in dims
    )
    assumptions: list[str] = [
        "所有尺寸偏差相互独立（RSS 统计叠加前提）；若尺寸间相关，RSS 结果不适用。",
        "非对称公差按中值对称化：mid_i = nominal_i + (plus_i − minus_i)/2，half_i = (plus_i + minus_i)/2；"
        "偏心偏移 eccentric_offset_mm = wc_mid_mm − nominal_gap_mm 全程保留，不丢弃。",
        "Worst-Case 极值法：wc_tol = Σ half_i，假设全部尺寸同时取到各自极限。",
        f"RSS 统计法：σ_i = half_i × k_i，σ_stack = sqrt(Σ σ_i²)，rss_tol = sigma_level × σ_stack；"
        f"本次 sigma_level = {sigma_level_v:g}。",
        "正态分布（normal）系数 k_i = 1 / (sigma_level × cpk_i)；cpk 默认 1.0 时 k_i = 1/sigma_level，"
        "rss_tol 严格退化为 sqrt(Σ half_i²)。",
        "均匀分布（uniform）系数 k_i = 1 / sqrt(3)（σ_i = half_i/√3，cpk 不适用被忽略）；"
        "均匀分布有界于 ±half_i，其 3σ 等效带可能宽于 ±half_i，仅用于与正态尺寸链横向比较。",
        "custom 分布无通用统计系数，按正态等效处理 k_i = 1/(sigma_level × cpk_i)，以用户 cpk 表达工艺能力。",
        "RSS 带以 wc_mid_mm（已含非对称偏心偏移）为中心，而非以 nominal_gap_mm 为中心。",
        f"estimated_out_of_spec_ppm 为「{PPM_BASIS}」：使用 math.erfc 按独立正态分布 N(wc_mid_mm, sigma_stack_mm²) 计算，"
        "非保证值、不构成合格率承诺。",
    ]
    if has_uniform:
        assumptions.append(
            "本尺寸链含 uniform 分布尺寸：正态近似越界概率会高估其尾部；若规格限落在 ±half_i 之外，"
            "均匀分布的真实越界概率为 0。"
        )
    if has_custom:
        assumptions.append("本尺寸链含 custom 分布尺寸：已按正态等效并采用用户 cpk，不等同于实测分布拟合。")
    if has_cpk_not_1:
        assumptions.append("本尺寸链含 cpk ≠ 1.0 的尺寸：σ_i = half_i/(sigma_level × cpk_i)，cpk 越大统计带越窄。")

    result: dict[str, Any] = {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "module": TOLERANCE_MODULE,
        "title": "1D 公差尺寸链栈分析（Worst-Case 极值法 + RSS 统计法）",
        "disclaimer": DISCLAIMER,
        "sigma_level": sigma_level_v,
        "dimension_count": len(dims),
        "nominal_gap_mm": nominal_gap,
        "eccentric_offset_mm": wc_mid - nominal_gap,
        "wc_mid_mm": wc_mid,
        "wc_tol_mm": wc_tol,
        "wc_min_mm": wc_min,
        "wc_max_mm": wc_max,
        "sigma_stack_mm": sigma_stack,
        "rss_tol_mm": rss_tol,
        "rss_min_mm": rss_min,
        "rss_max_mm": rss_max,
        "dimensions": dim_rows,
        "contribution_totals_pct": {
            "wc": wc_pct_total,
            "rss": rss_pct_total,
        },
        "coefficients": {
            "normal": "k = 1 / (sigma_level × cpk)",
            "uniform": "k = 1 / sqrt(3)",
            "custom": "k = 1 / (sigma_level × cpk)（正态等效）",
        },
        "formulas": {
            "nominal_gap_mm": "Σ sign_i × nominal_i",
            "mid_mm": "nominal_i + (plus_i − minus_i) / 2",
            "half_mm": "(plus_i + minus_i) / 2",
            "wc_tol_mm": "Σ half_i",
            "rss_tol_mm": "sigma_level × sqrt(Σ (half_i × k_i)²)",
            "out_of_spec_ppm": PPM_METHOD,
        },
        "assumptions": assumptions,
        "target_check": None,
        "wc_pass": None,
        "rss_pass": None,
        "margin_mm": None,
        "wc_margin_mm": None,
        "rss_margin_mm": None,
        "estimated_out_of_spec_ppm": None,
        "ppm_basis": None,
    }

    if t_min is None and t_max is None:
        return result

    # ---- 目标间隙判定 -------------------------------------------------------
    wc_lower_margin = (wc_min - t_min) if t_min is not None else None
    wc_upper_margin = (t_max - wc_max) if t_max is not None else None
    rss_lower_margin = (rss_min - t_min) if t_min is not None else None
    rss_upper_margin = (t_max - rss_max) if t_max is not None else None

    def _min_margin(lower: float | None, upper: float | None) -> float:
        vals = [v for v in (lower, upper) if v is not None]
        return min(vals)

    wc_margin = _min_margin(wc_lower_margin, wc_upper_margin)
    rss_margin = _min_margin(rss_lower_margin, rss_upper_margin)
    wc_pass = bool(wc_margin >= -EPS)
    rss_pass = bool(rss_margin >= -EPS)

    # 越界概率（基于独立正态假设的统计参考估算）
    mu = wc_mid
    sigma = sigma_stack
    z_lower = ((t_min - mu) / sigma) if (t_min is not None and sigma > 0.0) else None
    z_upper = ((t_max - mu) / sigma) if (t_max is not None and sigma > 0.0) else None
    if sigma > 0.0:
        lower_prob = normal_cdf(z_lower) if z_lower is not None else 0.0
        upper_prob = normal_upper_tail(z_upper) if z_upper is not None else 0.0
        total_prob = min(1.0, max(0.0, lower_prob + upper_prob))
        lower_ppm = lower_prob * 1e6
        upper_ppm = upper_prob * 1e6
    else:  # pragma: no cover - half_i > 0 且 k_i > 0 保证 sigma > 0，仅防御
        lower_prob = upper_prob = total_prob = 0.0
        lower_ppm = upper_ppm = 0.0
    if sigma <= 0.0:  # pragma: no cover - 防御性分支
        if (t_min is not None and mu < t_min - EPS) or (t_max is not None and mu > t_max + EPS):
            total_prob = 1.0
            lower_ppm = upper_ppm = 0.0
    estimated_ppm = total_prob * 1e6

    margin_block = {
        "wc_lower_mm": wc_lower_margin,
        "wc_upper_mm": wc_upper_margin,
        "wc_mm": wc_margin,
        "rss_lower_mm": rss_lower_margin,
        "rss_upper_mm": rss_upper_margin,
        "rss_mm": rss_margin,
    }

    target_check: dict[str, Any] = {
        "requested": True,
        "target_min_mm": t_min,
        "target_max_mm": t_max,
        "wc_min_mm": wc_min,
        "wc_max_mm": wc_max,
        "rss_min_mm": rss_min,
        "rss_max_mm": rss_max,
        "wc_pass": wc_pass,
        "rss_pass": rss_pass,
        "wc_margin_mm": wc_margin,
        "rss_margin_mm": rss_margin,
        "margin_mm": margin_block,
        "z_lower": z_lower,
        "z_upper": z_upper,
        "lower_tail_ppm": lower_ppm,
        "upper_tail_ppm": upper_ppm,
        "estimated_out_of_spec_ppm": estimated_ppm,
        "ppm_basis": PPM_BASIS,
        "ppm_method": PPM_METHOD,
    }

    result.update(
        {
            "target_check": target_check,
            "wc_pass": wc_pass,
            "rss_pass": rss_pass,
            "margin_mm": margin_block,
            "wc_margin_mm": wc_margin,
            "rss_margin_mm": rss_margin,
            "estimated_out_of_spec_ppm": estimated_ppm,
            "ppm_basis": PPM_BASIS,
        }
    )
    return result


# --------------------------------------------------------------------------- #
# ISO 286 常用孔轴配合参考表（少量典型配合 × 典型轴径段）
# --------------------------------------------------------------------------- #
# 每个轴径段（ISO 286 口径：下限开、上限闭）给出 IT 公差等级值（µm）与各基本偏差（µm）。
# hole: H 孔 EI = 0, ES = +IT(grade)； shaft: es / ei 按 ISO 286-2 基本偏差公开常用值。
# 每行均带 source_note，明确「离线整理未联网复核」。
_ISO_STEPS: list[dict[str, Any]] = [
    {
        "step_id": "over_10_to_18",
        "label": ">10–18 mm",
        "diameter_min_mm": 10.0,
        "diameter_max_mm": 18.0,
        "it_um": {"6": 11, "7": 18, "8": 27},
        "shaft_deviations_um": {
            "g6": (-6, -17),
            "h6": (0, -11),
            "k6": (12, 1),
            "p6": (29, 18),
            "f7": (-16, -34),
        },
    },
    {
        "step_id": "over_18_to_30",
        "label": ">18–30 mm",
        "diameter_min_mm": 18.0,
        "diameter_max_mm": 30.0,
        "it_um": {"6": 13, "7": 21, "8": 33},
        "shaft_deviations_um": {
            "g6": (-7, -20),
            "h6": (0, -13),
            "k6": (15, 2),
            "p6": (35, 22),
            "f7": (-20, -41),
        },
    },
    {
        "step_id": "over_30_to_50",
        "label": ">30–50 mm",
        "diameter_min_mm": 30.0,
        "diameter_max_mm": 50.0,
        "it_um": {"6": 16, "7": 25, "8": 39},
        "shaft_deviations_um": {
            "g6": (-9, -25),
            "h6": (0, -16),
            "k6": (18, 2),
            "p6": (42, 26),
            "f7": (-25, -50),
        },
    },
]

_ISO_FIT_SPECS: list[tuple[str, str, str]] = [
    ("H7/g6", "H7", "g6"),
    ("H7/h6", "H7", "h6"),
    ("H7/k6", "H7", "k6"),
    ("H7/p6", "H7", "p6"),
    ("H8/f7", "H8", "f7"),
]


def _build_iso_286_table() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for step in _ISO_STEPS:
        for fit, hole_grade, shaft_grade in _ISO_FIT_SPECS:
            hole_it_grade = hole_grade[1:]
            hole_it = int(step["it_um"][hole_it_grade])
            hole_ei = 0
            hole_es = hole_ei + hole_it
            shaft_es, shaft_ei = step["shaft_deviations_um"][shaft_grade]
            shaft_it = shaft_es - shaft_ei
            clearance_min = hole_ei - shaft_es
            clearance_max = hole_es - shaft_ei
            if clearance_min >= 0:
                fit_type = "clearance"
            elif clearance_max <= 0:
                fit_type = "interference"
            else:
                fit_type = "transition"
            rows.append(
                {
                    "fit": fit,
                    "fit_norm": fit.lower(),
                    "hole_grade": hole_grade,
                    "shaft_grade": shaft_grade,
                    "step_id": step["step_id"],
                    "diameter_step": step["label"],
                    "diameter_min_mm": step["diameter_min_mm"],
                    "diameter_max_mm": step["diameter_max_mm"],
                    "diameter_min_inclusive": False,
                    "diameter_max_inclusive": True,
                    "hole_it_um": hole_it,
                    "shaft_it_um": shaft_it,
                    "hole_es_um": hole_es,
                    "hole_ei_um": hole_ei,
                    "shaft_es_um": shaft_es,
                    "shaft_ei_um": shaft_ei,
                    "clearance_min_um": clearance_min,
                    "clearance_max_um": clearance_max,
                    "clearance_min_mm": round(clearance_min / 1000.0, 6),
                    "clearance_max_mm": round(clearance_max / 1000.0, 6),
                    "fit_type": fit_type,
                    "source_note": ISO_286_SOURCE_NOTE,
                }
            )
    return rows


ISO_286_FITS: list[dict[str, Any]] = _build_iso_286_table()


def _normalize_fit_id(fit_id: Any) -> str:
    if not isinstance(fit_id, str) or not fit_id.strip():
        raise ToleranceInputError(
            "UNKNOWN_FIT",
            f"fit 必须是非空字符串（如 'H7/g6'），实际收到 {_short_repr(fit_id)}",
            field="fit",
        )
    norm = fit_id.strip().replace(" ", "").replace("-", "/").replace("_", "/").lower()
    return norm


def list_iso_fits(
    fit_id: str | None = None,
    diameter_mm: float | None = None,
) -> list[dict[str, Any]]:
    """查询 ISO 286 常用配合表（返回条目的深拷贝）。

    Parameters
    ----------
    fit_id:
        可选配合名，如 ``"H7/g6"`` / ``"H7/h6"``（大小写与 ``-``/``_`` 分隔不敏感）；
        未知配合抛 ``ToleranceInputError(UNKNOWN_FIT)``。
    diameter_mm:
        可选公称直径（mm，有限且 > 0）；按 ISO 286 口径过滤 ``min < d <= max`` 的轴径段。

    Returns
    -------
    list[dict]
        匹配条目列表；只给 ``diameter_mm`` 且不在已收录轴径段内时返回空列表（由
        :func:`query_iso_fits` 负责给出 warning；:func:`get_iso_fit` 则报 DIAMETER_OUT_OF_RANGE）。
    """
    fit_norm: str | None = None
    if fit_id is not None:
        fit_norm = _normalize_fit_id(fit_id)
        if not any(row["fit_norm"] == fit_norm for row in ISO_286_FITS):
            known = sorted({row["fit"] for row in ISO_286_FITS})
            raise ToleranceInputError(
                "UNKNOWN_FIT",
                f"未知配合 {fit_id!r}；已收录配合：{known}",
                field="fit",
            )
    d: float | None = None
    if diameter_mm is not None:
        if isinstance(diameter_mm, str):
            try:
                diameter_mm = float(diameter_mm.strip())
            except Exception:
                raise ToleranceInputError(
                    "INVALID_DIAMETER",
                    f"diameter_mm 必须是数值（mm），实际收到 {_short_repr(diameter_mm)}",
                    field="diameter_mm",
                ) from None
        d = _finite_number(diameter_mm, "diameter_mm", code="INVALID_DIAMETER")
        if d <= 0.0:
            raise ToleranceInputError(
                "INVALID_DIAMETER", f"diameter_mm 必须 > 0，实际收到 {d!r}", field="diameter_mm"
            )
    out: list[dict[str, Any]] = []
    for row in ISO_286_FITS:
        if fit_norm is not None and row["fit_norm"] != fit_norm:
            continue
        if d is not None and not (row["diameter_min_mm"] < d <= row["diameter_max_mm"]):
            continue
        out.append(copy.deepcopy(row))
    return out


def get_iso_fit(fit_id: str, diameter_mm: float) -> dict[str, Any]:
    """按配合名 + 公称直径查单条 ISO 286 配合记录。

    Raises
    ------
    ToleranceInputError
        ``UNKNOWN_FIT``（未收录配合）、``INVALID_DIAMETER``（非法直径）、
        ``DIAMETER_OUT_OF_RANGE``（直径不在已收录轴径段 10–50 mm 内）。
    """
    fit_norm = _normalize_fit_id(fit_id)
    if not any(row["fit_norm"] == fit_norm for row in ISO_286_FITS):
        known = sorted({row["fit"] for row in ISO_286_FITS})
        raise ToleranceInputError(
            "UNKNOWN_FIT", f"未知配合 {fit_id!r}；已收录配合：{known}", field="fit"
        )
    if isinstance(diameter_mm, str):
        try:
            diameter_mm = float(diameter_mm.strip())
        except Exception:
            raise ToleranceInputError(
                "INVALID_DIAMETER", f"diameter_mm 必须是数值（mm），实际收到 {_short_repr(diameter_mm)}", field="diameter_mm"
            ) from None
    d = _finite_number(diameter_mm, "diameter_mm", code="INVALID_DIAMETER")
    if d <= 0.0:
        raise ToleranceInputError("INVALID_DIAMETER", f"diameter_mm 必须 > 0，实际收到 {d!r}", field="diameter_mm")
    matches = list_iso_fits(fit_id=fit_id, diameter_mm=d)
    if not matches:
        covered = sorted({row["diameter_step"] for row in ISO_286_FITS})
        raise ToleranceInputError(
            "DIAMETER_OUT_OF_RANGE",
            f"公称直径 {d:g} mm 不在已收录轴径段 {covered} 内（ISO 286 口径：下限开、上限闭）",
            field="diameter_mm",
        )
    return matches[0]


def iso_fits_document() -> dict[str, Any]:
    """ISO 286 常用配合参考表完整文档（JSON 可序列化）。"""
    fits = sorted({row["fit"] for row in ISO_286_FITS})
    steps = [
        {
            "step_id": s["step_id"],
            "label": s["label"],
            "diameter_min_mm": s["diameter_min_mm"],
            "diameter_max_mm": s["diameter_max_mm"],
            "it_um": dict(s["it_um"]),
        }
        for s in _ISO_STEPS
    ]
    return {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "module": ISO_FITS_MODULE,
        "title": "ISO 286 常用孔轴配合查询表（少量典型配合，离线参考）",
        "standard": ISO_286_STANDARD,
        "source_note": ISO_286_SOURCE_NOTE,
        "disclaimer": ISO_286_DISCLAIMER,
        "fits_available": fits,
        "diameter_steps": steps,
        "count": len(ISO_286_FITS),
        "entries": copy.deepcopy(ISO_286_FITS),
    }


def query_iso_fits(
    fit_id: str | None = None,
    diameter_mm: Any = None,
) -> dict[str, Any]:
    """API 用查询：返回带 query/count/warnings 的 JSON 文档。

    - ``fit_id`` 未知 → ``UNKNOWN_FIT``（API 映射 404）；
    - 同时给出已知 ``fit_id`` 与 ``diameter_mm`` 但该配合未收录此轴径段 → ``DIAMETER_OUT_OF_RANGE``（422）；
    - 仅给 ``diameter_mm`` 且不在已收录范围 → 200、``count=0`` + warning（不编造数据）。
    """
    fit_label: str | None = None
    if fit_id is not None:
        request_fit = fit_id
        fit_norm = _normalize_fit_id(fit_id)
        matched_fit = [row for row in ISO_286_FITS if row["fit_norm"] == fit_norm]
        if not matched_fit:
            known = sorted({row["fit"] for row in ISO_286_FITS})
            raise ToleranceInputError(
                "UNKNOWN_FIT", f"未知配合 {request_fit!r}；已收录配合：{known}", field="fit"
            )
        fit_label = matched_fit[0]["fit"]

    d: float | None = None
    if diameter_mm is not None and diameter_mm != "":
        if isinstance(diameter_mm, str):
            try:
                diameter_mm = float(diameter_mm.strip())
            except Exception:
                raise ToleranceInputError(
                    "INVALID_DIAMETER",
                    f"diameter_mm 必须是数值（mm），实际收到 {_short_repr(diameter_mm)}",
                    field="diameter_mm",
                ) from None
        d = _finite_number(diameter_mm, "diameter_mm", code="INVALID_DIAMETER")
        if d <= 0.0:
            raise ToleranceInputError(
                "INVALID_DIAMETER", f"diameter_mm 必须 > 0，实际收到 {d!r}", field="diameter_mm"
            )

    matches = list_iso_fits(fit_id=fit_label, diameter_mm=d)
    if fit_label is not None and d is not None and not matches:
        covered = sorted({row["diameter_step"] for row in ISO_286_FITS})
        raise ToleranceInputError(
            "DIAMETER_OUT_OF_RANGE",
            f"配合 {fit_label} 未收录公称直径 {d:g} mm 的轴径段（已收录：{covered}；ISO 286 口径：下限开、上限闭）",
            field="diameter_mm",
        )

    warnings: list[str] = []
    if not matches:
        covered_mm = sorted({(row["diameter_min_mm"], row["diameter_max_mm"]) for row in ISO_286_FITS})
        warnings.append(
            f"公称直径 {d:g} mm 不在已收录轴径段 {covered_mm}（下限开、上限闭）内；未返回任何配合记录，绝不外推。"
        )

    return {
        "ok": True,
        "schema_version": SCHEMA_VERSION,
        "module": ISO_FITS_MODULE,
        "title": "ISO 286 常用孔轴配合查询表（少量典型配合，离线参考）",
        "standard": ISO_286_STANDARD,
        "source_note": ISO_286_SOURCE_NOTE,
        "disclaimer": ISO_286_DISCLAIMER,
        "fits_available": sorted({row["fit"] for row in ISO_286_FITS}),
        "diameter_steps": [
            {
                "step_id": s["step_id"],
                "label": s["label"],
                "diameter_min_mm": s["diameter_min_mm"],
                "diameter_max_mm": s["diameter_max_mm"],
            }
            for s in _ISO_STEPS
        ],
        "query": {"fit": fit_label, "diameter_mm": d},
        "count": len(matches),
        "fits": matches,
        "warnings": warnings,
    }


__all__ = [
    "DEFAULT_CPK",
    "DISCLAIMER",
    "DISTRIBUTIONS",
    "EPS",
    "ISO_286_DISCLAIMER",
    "ISO_286_FITS",
    "ISO_286_SOURCE_NOTE",
    "ISO_286_STANDARD",
    "PPM_BASIS",
    "PPM_METHOD",
    "SCHEMA_VERSION",
    "SIGMA_LEVEL_DEFAULT",
    "TOLERANCE_MODULE",
    "ToleranceDimension",
    "ToleranceInputError",
    "VALID_SIGNS",
    "analyze_tolerance_stack",
    "get_iso_fit",
    "iso_fits_document",
    "list_iso_fits",
    "normal_cdf",
    "normal_upper_tail",
    "normalize_dimensions",
    "query_iso_fits",
]
