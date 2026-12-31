"""Interactive clarification session: verbatim open_questions -> user answers -> real build123d 3D.

The 4 ``ready=false`` public drawings (``bracket`` / ``enclosure`` / ``bridge_block`` /
``heat_sink``) are blocked by the strict uniqueness gate in
``ais.pipeline.drawing_to_spec``.  This module turns those blocks into an
interactive, honest clarification loop:

    1. ``build_clarification_schema(record)`` returns one control per EXACT
       verbatim ``open_question`` string produced by ``drawing_to_spec``
       (1:1 linkage asserted at runtime — every question gets exactly one
       control, no question may be left unmapped, no extra question invented).
    2. ``apply_answers(record, answers)`` applies partial or complete user
       answers.  It NEVER assumes a default for an unanswered question:
         * any control unanswered  -> ``ready=false``, remaining verbatim
           ``open_questions`` listed, NO spec_v1, NO build, NO mesh;
         * all controls answered   -> re-runs ``drawing_to_spec`` on the
           augmented parameters (original drawing parameters + explicitly
           tagged ``source=user_clarification`` parameters) and, when ready,
           runs ``validate_spec`` + the build123d 0.15 sandbox
           (``ais.pipeline.run_part``) -> real bbox / volume / solid_count /
           C1-C4 gates / STL mesh.
    3. Provenance is explicit and never disguised: parameters coming from a
       user answer are labelled ``人工确认 (user_clarification)``; parameters
       read off the drawing stay ``图纸提取 (drawing)``; computed quantities are
       ``推导 (derived)`` with their formula.  The v1 PartSpec collapses
       provenance to ``source=user/confirmed=true`` (v1.0 schema enum), so the
       authoritative provenance travels in the enriched v2 spec
       (``spec_v2["provenance"]`` + per-parameter ``provenance_label``) and in
       the outcome returned here.

Zero LLM calls, zero network, zero ground-truth peeking.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import math
import struct
from pathlib import Path
from typing import Any, Mapping, Sequence

from ais.pipeline.drawing_to_spec import map_prediction_record
from ais.spec import validate_spec

__all__ = [
    "CLARIFY_SCHEMA_VERSION",
    "READINESS_POLICY",
    "CANONICAL_ANSWER_SETS",
    "build_clarification_schema",
    "normalize_answers",
    "answers_fingerprint",
    "apply_answers",
    "stl_to_indexed_mesh",
]

CLARIFY_SCHEMA_VERSION = "ais-clarify-v1"
READINESS_POLICY = (
    "all verbatim open_questions must be explicitly answered by the user; "
    "no default answer is ever assumed — any unanswered control keeps ready=false"
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_L3_SCRIPT = _REPO_ROOT / "scripts" / "l3_drawing_e2e.py"

PROVENANCE_LABELS = {
    "drawing": "图纸提取 (drawing)",
    "user_clarification": "人工确认 (user_clarification)",
    "derived": "推导 (derived, 公式见 derived_items)",
}


# ---------------------------------------------------------------------------
# Canonical complete answer sets (ONE example answer set per variant; every
# value is an explicit user choice — never pre-filled by the UI or backend)
# ---------------------------------------------------------------------------
CANONICAL_ANSWER_SETS: dict[str, list[dict[str, Any]]] = {
    "heat_sink": [
        {
            "id": "pitch",
            "name": "标准答案组 A · fin_spacing=12 = 中心距 pitch",
            "note": "5 片×2 mm 居中：总占宽 50 mm，每侧边距 5 mm；鳍片高 15 mm；鳍片长 60 mm 沿 X 贯穿 → ready=true",
            "answers": {
                "q0_total_height": "includes_base",
                "q1_fin_count": {"fin_count": 5},
                "q2_spacing_semantics": "pitch",
                "q3_centered": "centered",
                "q4_fin_length": {"fin_length": 60},
                "q5_orientation": "x_full_length_array_y",
            },
        },
        {
            "id": "gap",
            "name": "标准答案组 B · fin_spacing=12 = 净间隙 gap",
            "note": "中心距 = gap+厚 = 14 mm；5 片×2 mm 居中：总占宽 58 mm，每侧边距 1 mm → ready=true（与 A 的网格/位置不同）",
            "answers": {
                "q0_total_height": "includes_base",
                "q1_fin_count": {"fin_count": 5},
                "q2_spacing_semantics": "gap",
                "q3_centered": "centered",
                "q4_fin_length": {"fin_length": 60},
                "q5_orientation": "x_full_length_array_y",
            },
        },
    ],
    "enclosure": [
        {
            "id": "open_top",
            "name": "标准答案组 A · 开口 open-top + 底板厚 = 壁厚 3 mm",
            "note": "内腔 114×74×37 mm；底面 4×Ø4 通孔（距边 10 mm）→ ready=true",
            "answers": {
                "q0_top_type": "open_top",
                "q1_bottom_thickness": {"bottom_thickness": 3},
                "q2_holes_face": "bottom_z",
                "q3_cavity": "uniform_inset",
            },
        },
        {
            "id": "closed",
            "name": "标准答案组 B · 封闭 closed + 底板厚 = 壁厚 3 mm",
            "note": "六面封闭壳体，内腔 114×74×34 mm（顶壁厚 3 mm）；底面 4×Ø4 通孔 → ready=true（体积与 A 不同）",
            "answers": {
                "q0_top_type": "closed",
                "q1_bottom_thickness": {"bottom_thickness": 3},
                "q2_holes_face": "bottom_z",
                "q3_cavity": "uniform_inset",
            },
        },
    ],
    "bridge_block": [
        {
            "id": "canonical",
            "name": "标准答案组 · 居中 20×20 方形通槽 + 4 孔 (10/70, 10/30)",
            "note": "槽中心 (40, 20) 沿 Z 贯穿；4×Ø6 孔心 (10,10)/(70,10)/(10,30)/(70,30) → ready=true",
            "answers": {
                "q0_cutout_center": "centered",
                "q1_cutout_shape": "square_through_z",
                "q2_hole_coords": {"hole_x1": 10, "hole_x2": 70, "hole_y1": 10, "hole_y2": 30},
                "q3_bare_dims": True,
            },
        },
    ],
    "bracket": [
        {
            "id": "canonical",
            "name": "标准答案组 · 两板厚 8 + 底板 2 孔 (20,25)/(60,25) + 竖板 2 孔 z=35 y=15/35",
            "note": "底板 80×50×8 + 左端竖板 8×50×60；4×Ø5（底板 2 孔 Z 向 + 竖板 2 孔 X 向）→ ready=true",
            "answers": {
                "q0_thickness": "both_8",
                "q1_hole_faces": "base2_z_plate2_y",
                "q2_hole_positions": {
                    "hole_x1": 20,
                    "hole_x2": 60,
                    "hole_y": 25,
                    "upper_hole_z": 35,
                    "upper_hole_y1": 15,
                    "upper_hole_y2": 35,
                    "total_height": 60,
                },
                "q3_bare_dims": True,
            },
        },
    ],
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _fmt(v: Any) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    return f"{f:.4f}".rstrip("0").rstrip(".")


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(float(v)) else None
    if isinstance(v, str) and v.strip():
        try:
            f = float(v.strip())
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


def _param_value(record: Mapping[str, Any], name: str) -> float | None:
    spec = record.get("spec") if isinstance(record.get("spec"), Mapping) else record
    for p in spec.get("parameters") or []:
        if not isinstance(p, Mapping):
            continue
        if str(p.get("name") or "").strip().lower() == name:
            v = p.get("value_mm") if _num(p.get("value_mm")) is not None else p.get("value")
            return _num(v)
    return None


def _dim_count_for_value(record: Mapping[str, Any], value: float) -> int | None:
    for d in record.get("claimed_dims") or []:
        if not isinstance(d, Mapping):
            continue
        v = d.get("value_mm") if _num(d.get("value_mm")) is not None else d.get("value")
        if _num(v) is not None and abs(float(v) - float(value)) <= 1e-6:
            try:
                return int(d.get("count") or 1)
            except (TypeError, ValueError):
                return 1
    return None


def _uc_param(name: str, value: float, *, note: str, description: str, unit: str = "mm") -> dict[str, Any]:
    """Raw parameter supplied by a user clarification answer (provenance=user_clarification)."""
    return {
        "name": name,
        "value": value,
        "value_mm": value,
        "unit": unit,
        "source": "user_clarification",
        "confirmed": True,
        "confidence": 1.0,
        "clarification_note": note,
        "description": description,
    }


def _load_l3_module():
    spec = importlib.util.spec_from_file_location("ais_l3_drawing_e2e_clarify", _L3_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Binary STL -> compact indexed mesh (identical to build_webui_v2_demo.py)
# ---------------------------------------------------------------------------
try:  # numpy is a repo runtime dependency (see pyproject)
    import numpy as _np

    _STL_RECORD = _np.dtype([("normal", "<3f4"), ("v", "<9f4"), ("attr", "<u2")])
except Exception:  # pragma: no cover - numpy always present in the repo venv
    _np = None
    _STL_RECORD = None


def stl_to_indexed_mesh(stl_bytes: bytes, *, decimals: int = 4) -> dict[str, Any]:
    """Parse binary STL into a deduplicated indexed mesh (mm, float positions)."""
    if _np is None:  # pragma: no cover
        raise RuntimeError("numpy is required to parse STL meshes")
    if len(stl_bytes) < 84:
        raise ValueError("STL too short")
    n_tri = struct.unpack_from("<I", stl_bytes, 80)[0]
    expected = 84 + 50 * n_tri
    if len(stl_bytes) != expected:
        raise ValueError(
            f"binary STL size mismatch: got {len(stl_bytes)} bytes, expected {expected} for {n_tri} triangles"
        )
    rec = _np.frombuffer(stl_bytes, dtype=_STL_RECORD, count=n_tri, offset=84)
    verts = rec["v"].reshape(-1, 3).astype(_np.float64)
    rounded = _np.round(verts, decimals)
    uniq, inv = _np.unique(rounded, axis=0, return_inverse=True)
    indices = inv.astype(_np.int64).reshape(-1, 3)
    v0 = uniq[indices[:, 0]]
    v1 = uniq[indices[:, 1]]
    v2 = uniq[indices[:, 2]]
    vol = float(_np.einsum("ij,ij->i", v0, _np.cross(v1, v2)).sum() / 6.0)
    bmin = uniq.min(axis=0)
    bmax = uniq.max(axis=0)
    positions: list[float] = []
    for x, y, z in uniq.tolist():
        positions.extend([round(float(x), decimals), round(float(y), decimals), round(float(z), decimals)])
    return {
        "triangles": int(n_tri),
        "vertices": int(len(uniq)),
        "positions": positions,
        "indices": [int(i) for i in indices.reshape(-1).tolist()],
        "mesh_volume_mm3": round(vol, 6),
        "mesh_bbox_min_mm": [round(float(v), 6) for v in bmin.tolist()],
        "mesh_bbox_max_mm": [round(float(v), 6) for v in bmax.tolist()],
        "mesh_bbox_mm": [round(float(v), 6) for v in (bmax - bmin).tolist()],
        "stl_bytes": len(stl_bytes),
    }


# ---------------------------------------------------------------------------
# Clarification schema: ONE control per EXACT verbatim open_question
# ---------------------------------------------------------------------------
def _match_question(qs: Sequence[str], used: list[bool], need: Sequence[Sequence[str]], family: str) -> tuple[int, str]:
    for i, q in enumerate(qs):
        if used[i]:
            continue
        if all(all(tok in q for tok in group) for group in need):
            used[i] = True
            return i, q
    raise RuntimeError(f"{family}: no verbatim open_question matches {need!r}; open_questions={list(qs)!r}")


def _control(
    cid: str,
    index: int,
    verbatim: str,
    short_label: str,
    kind: str,
    *,
    options: list[dict[str, Any]] | None = None,
    fields: list[dict[str, Any]] | None = None,
    confirm_label: str | None = None,
    hint: str | None = None,
    unit: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": cid,
        "index": int(index),
        "verbatim_question": verbatim,
        "short_label": short_label,
        "kind": kind,
    }
    if options is not None:
        out["options"] = options
    if fields is not None:
        out["fields"] = fields
    if confirm_label is not None:
        out["confirm_label"] = confirm_label
    if hint is not None:
        out["hint"] = hint
    if unit is not None:
        out["unit"] = unit
    return out


def _field(name: str, label: str, unit: str = "mm", placeholder: str = "") -> dict[str, Any]:
    return {"name": name, "label": label, "unit": unit, "placeholder": placeholder}


def _build_controls(record: Mapping[str, Any], family: str, qs: Sequence[str]) -> list[dict[str, Any]]:
    used = [False] * len(qs)
    controls: list[dict[str, Any]] = []

    if family == "heat_sink":
        th = _param_value(record, "total_height")
        bh = _param_value(record, "base_height")
        fh = (th - bh) if (th is not None and bh is not None) else None
        sp = _param_value(record, "fin_spacing")
        fw = _param_value(record, "fin_thickness")
        w = _param_value(record, "width")
        ln = _param_value(record, "length")
        cnt = _dim_count_for_value(record, fw) if fw is not None else None
        span_pitch = span_gap = mp = mg = None
        if sp is not None and fw is not None and cnt and w is not None:
            span_pitch = (cnt - 1) * sp + fw
            span_gap = cnt * fw + (cnt - 1) * sp
            mp = (w - span_pitch) / 2.0
            mg = (w - span_gap) / 2.0

        i, q = _match_question(qs, used, [("total_height", "整体高度")], family)
        controls.append(
            _control(
                "q0_total_height", i, q, "total_height 是否为含底板的整体高度", "choice",
                options=[
                    {
                        "value": "includes_base",
                        "label": f"是 — total_height={_fmt(th)} 含 {_fmt(bh)} mm 底板（推导鳍片高 = {_fmt(fh)} mm）"
                        if fh is not None
                        else "是 — total_height 为含底板的整体高度",
                    },
                    {
                        "value": "excludes_base",
                        "label": f"否 — total_height={_fmt(th)} 仅为鳍片高（不含底板 {_fmt(bh)} mm）"
                        if th is not None
                        else "否 — total_height 仅为鳍片高",
                    },
                ],
            )
        )

        i, q = _match_question(qs, used, [("鳍片数量",)], family)
        controls.append(
            _control(
                "q1_fin_count", i, q, "确认鳍片数量 fin_count", "numbers",
                unit="count",
                fields=[_field("fin_count", "鳍片数量（片）", "count", f"图纸标注重数 = {cnt}" if cnt else "输入鳍片数量")],
                hint="图纸上 5×2 的「5」只是标注重数，不是命名参数；请明确填写鳍片数量。",
            )
        )

        i, q = _match_question(qs, used, [("语义不唯一", "pitch", "gap")], family)
        pitch_lbl = (
            f"中心距 pitch — 相邻鳍片中心到中心 = {_fmt(sp)} mm（{cnt} 片×{_fmt(fw)} mm 居中：总占宽 {_fmt(span_pitch)} mm，每侧边距 {_fmt(mp)} mm）"
            if span_pitch is not None
            else "中心距 pitch — 相邻鳍片中心到中心"
        )
        gap_lbl = (
            f"净间隙 gap — 相邻鳍片净空 = {_fmt(sp)} mm（{cnt} 片×{_fmt(fw)} mm 居中：总占宽 {_fmt(span_gap)} mm，每侧边距 {_fmt(mg)} mm；中心距 = gap + 鳍片厚 = {_fmt(sp + fw)} mm）"
            if span_gap is not None
            else "净间隙 gap — 相邻鳍片之间的净空"
        )
        controls.append(
            _control(
                "q2_spacing_semantics", i, q, "fin_spacing=12 是中心距 pitch 还是净间隙 gap", "choice",
                options=[{"value": "pitch", "label": pitch_lbl}, {"value": "gap", "label": gap_lbl}],
            )
        )

        i, q = _match_question(qs, used, [("定位未说明",)], family)
        controls.append(
            _control(
                "q3_centered", i, q, "鳍片阵列在宽度方向如何定位", "choice",
                options=[
                    {"value": "centered", "label": f"居中对称（centered=true）：阵列以 {_fmt(w)} mm 宽度中线居中" if w is not None else "居中对称（centered=true）"},
                    {"value": "from_edge", "label": "从一侧边缘起排（未给出起始偏移 → 仍不构建）"},
                ],
            )
        )

        i, q = _match_question(qs, used, [("鳍片长度未给出",)], family)
        controls.append(
            _control(
                "q4_fin_length", i, q, "鳍片长度 fin_length（沿 X）", "numbers",
                fields=[_field("fin_length", "单片鳍片长 X（mm）", "mm", f"图纸底板长 = {_fmt(ln)}" if ln is not None else "输入鳍片长度")],
            )
        )

        i, q = _match_question(qs, used, [("鳍片沿哪个方向排布",)], family)
        controls.append(
            _control(
                "q5_orientation", i, q, "鳍片排布方向与是否与底板同宽", "choice",
                options=[
                    {
                        "value": "x_full_length_array_y",
                        "label": f"鳍片沿 X 方向贯通（长 = 鳍片长，底部长 {_fmt(ln)} mm），沿 Y 方向阵列排布；鳍片宽 = 鳍片厚 {_fmt(fw)} mm（不与底板同宽）"
                        if (ln is not None and fw is not None)
                        else "鳍片沿 X 方向贯通、沿 Y 方向阵列排布；鳍片宽 = 鳍片厚",
                    },
                    {"value": "other", "label": "其他方向 / 与底板同宽（本演示生成器不支持 → 仍不构建）"},
                ],
            )
        )

    elif family == "enclosure":
        wt = _param_value(record, "wall_thickness")
        ln = _param_value(record, "length")
        w = _param_value(record, "width")
        h = _param_value(record, "height")
        hd = _param_value(record, "hole_diameter")
        ho = _param_value(record, "hole_offset")
        inner = (
            f"内腔长宽 = length−2·wall_thickness × width−2·wall_thickness = {_fmt(ln - 2 * wt)} × {_fmt(w - 2 * wt)} mm"
            if (ln is not None and w is not None and wt is not None)
            else "内腔长宽 = length−2·wall_thickness × width−2·wall_thickness"
        )

        i, q = _match_question(qs, used, [("开口", "封闭")], family)
        controls.append(
            _control(
                "q0_top_type", i, q, "外壳顶部：开口 open-top 还是封闭 closed", "choice",
                options=[
                    {"value": "open_top", "label": "开口（open-top）：顶部敞口，内腔从底面以上一直开到顶"},
                    {"value": "closed", "label": f"封闭（closed）：六面封闭，顶壁厚 = wall_thickness = {_fmt(wt)} mm" if wt is not None else "封闭（closed）：六面封闭壳体"},
                ],
            )
        )

        i, q = _match_question(qs, used, [("底板厚度未单独给出",)], family)
        controls.append(
            _control(
                "q1_bottom_thickness", i, q, "底板厚度 bottom_thickness", "numbers",
                fields=[_field("bottom_thickness", "底板厚度 Z（mm）", "mm", f"与壁厚相同则填 {_fmt(wt)}；不同则填实际底板厚" if wt is not None else "输入底板厚度")],
                hint="填与 wall_thickness 相同的值表示「壁厚同时作为底板厚度」；填其他值表示底板单独厚度。",
            )
        )

        i, q = _match_question(qs, used, [("通孔所在面",)], family)
        hole_lbl = (
            f"是：{_fmt(hd)}×4 通孔位于底面、沿 Z 向贯穿底板，孔心距相邻两边 hole_offset = {_fmt(ho)} mm（四角）"
            if (hd is not None and ho is not None)
            else "是：通孔位于底面、沿 Z 向贯穿，孔心距边 hole_offset（四角）"
        )
        controls.append(
            _control(
                "q2_holes_face", i, q, "通孔所在面与贯穿方向", "choice",
                options=[
                    {"value": "bottom_z", "label": hole_lbl},
                    {"value": "other", "label": "否（其他面 / 其他方向 → 本演示不支持，仍不构建）"},
                ],
            )
        )

        i, q = _match_question(qs, used, [("内腔是否按",)], family)
        controls.append(
            _control(
                "q3_cavity", i, q, "内腔是否按壁厚等厚内缩", "choice",
                options=[
                    {"value": "uniform_inset", "label": f"是：{inner}"},
                    {"value": "other", "label": "否（其他内腔形式 → 仍不构建）"},
                ],
            )
        )

    elif family == "bridge_block":
        ln = _param_value(record, "length_overall")
        w = _param_value(record, "width_overall")
        h = _param_value(record, "height_overall")
        cs = _param_value(record, "cutout_size")
        hd = _param_value(record, "hole_diameter")
        cx0 = (ln / 2.0) if ln is not None else None
        cy0 = (w / 2.0) if w is not None else None

        i, q = _match_question(qs, used, [("中心通槽位置未绑定",)], family)
        controls.append(
            _control(
                "q0_cutout_center", i, q, "中心通槽位置 cutout_x / cutout_y", "choice",
                options=[
                    {
                        "value": "centered",
                        "label": f"居中：槽中心位于板中心 (length/2={_fmt(cx0)}, width/2={_fmt(cy0)})"
                        if (cx0 is not None and cy0 is not None)
                        else "居中：槽中心位于板中心 (length/2, width/2)",
                    },
                    {
                        "value": "custom",
                        "label": "不居中：另填 cutout_x / cutout_y",
                        "requires_fields": True,
                    },
                ],
                fields=[_field("cutout_x", "槽中心 X（mm）"), _field("cutout_y", "槽中心 Y（mm）")],
            )
        )

        i, q = _match_question(qs, used, [("通槽形状/方向未说明",)], family)
        controls.append(
            _control(
                "q1_cutout_shape", i, q, "通槽形状与贯穿方向", "choice",
                options=[
                    {
                        "value": "square_through_z",
                        "label": f"{_fmt(cs)}×{_fmt(cs)} 正方形截面，沿 Z 向贯穿（块高 {_fmt(h)} mm 全高）"
                        if (cs is not None and h is not None)
                        else "正方形截面沿 Z 向贯穿",
                    },
                    {"value": "other", "label": "单方向矩形槽 / 其他形状（本演示不支持 → 仍不构建）"},
                ],
            )
        )

        i, q = _match_question(qs, used, [("通孔坐标未绑定",)], family)
        controls.append(
            _control(
                "q2_hole_coords", i, q, "4×通孔坐标 hole_x1 / hole_x2 / hole_y1 / hole_y2", "numbers",
                fields=[
                    _field("hole_x1", "左列孔 X（mm）"),
                    _field("hole_x2", "右列孔 X（mm）"),
                    _field("hole_y1", "下排孔 Y（mm）"),
                    _field("hole_y2", "上排孔 Y（mm）"),
                ],
                hint=(
                    f"图纸裸尺寸：10 / 10 / 20 / 30 / 70；4×Ø{_fmt(hd)}。请把每条裸尺寸明确对应到孔坐标。"
                    if hd is not None
                    else "请把图纸裸尺寸明确对应到 4 个孔坐标。"
                ),
            )
        )

        i, q = _match_question(qs, used, [("未绑定裸尺寸",)], family)
        controls.append(
            _control(
                "q3_bare_dims", i, q, "确认未绑定裸尺寸已逐一绑定", "confirm",
                confirm_label="确认：裸尺寸 10 / 10 / 20 / 30 / 70 已逐一绑定到参数（10=hole_x1，10=hole_y1，70=hole_x2，30=hole_y2，20=通槽第二方向边长）",
            )
        )

    elif family == "bracket":
        t = _param_value(record, "thickness")
        ln = _param_value(record, "overall_length")
        w = _param_value(record, "overall_width")
        hd = _param_value(record, "hole_diameter")

        i, q = _match_question(qs, used, [("厚度标注",)], family)
        controls.append(
            _control(
                "q0_thickness", i, q, "厚度归属：底板厚与竖板厚", "choice",
                options=[
                    {
                        "value": "both_8",
                        "label": f"两块板厚相同，均为 {_fmt(t)} mm：底板 base_thickness={_fmt(t)}，竖板 plate_thickness={_fmt(t)}"
                        if t is not None
                        else "两块板厚相同",
                    },
                    {
                        "value": "custom",
                        "label": "两块板厚分别指定：另填 base_thickness / plate_thickness",
                        "requires_fields": True,
                    },
                ],
                fields=[_field("base_thickness", "底板厚度 Z（mm）"), _field("plate_thickness", "竖板厚度 X（mm）")],
            )
        )

        i, q = _match_question(qs, used, [("孔面归属不明",)], family)
        controls.append(
            _control(
                "q1_hole_faces", i, q, "4 个通孔的面归属与轴向", "choice",
                options=[
                    {
                        "value": "base2_z_plate2_y",
                        "label": "底面 2 孔沿 Z 向贯穿底板 + 竖板 2 孔沿 X 向贯穿竖板厚度（共 4 孔，2+2）",
                    },
                    {"value": "other", "label": "其他分配（本演示不支持 → 仍不构建）"},
                ],
            )
        )

        i, q = _match_question(qs, used, [("缺少孔位参数",)], family)
        controls.append(
            _control(
                "q2_hole_positions", i, q, "孔位与竖板尺寸：hole_x1 / hole_x2 / hole_y / upper_hole_z / upper_hole_y1 / upper_hole_y2 / total_height", "numbers",
                fields=[
                    _field("hole_x1", "底板左孔 X（mm）"),
                    _field("hole_x2", "底板右孔 X（mm）"),
                    _field("hole_y", "底板孔 Y（mm）"),
                    _field("upper_hole_z", "竖板孔中心 Z（mm）"),
                    _field("upper_hole_y1", "竖板孔 1 的 Y（mm）"),
                    _field("upper_hole_y2", "竖板孔 2 的 Y（mm）"),
                    _field("total_height", "竖板总高 Z（mm）"),
                ],
                hint=(
                    f"图纸裸尺寸：8 / 20 / 25 / 35 / 60 / 60；外形 overall_length={_fmt(ln)}、overall_width={_fmt(w)}、4×Ø{_fmt(hd)}。"
                    if (ln is not None and w is not None and hd is not None)
                    else "请把图纸裸尺寸明确对应到各孔位坐标与竖板总高。"
                ),
            )
        )

        i, q = _match_question(qs, used, [("未绑定裸尺寸",)], family)
        controls.append(
            _control(
                "q3_bare_dims", i, q, "确认未绑定裸尺寸已逐一绑定", "confirm",
                confirm_label="确认：裸尺寸 8 / 20 / 25 / 35 / 60 / 60 已逐一绑定（8=竖板厚，20=hole_x1，25=hole_y，35=upper_hole_z，60=hole_x2，60=total_height）",
            )
        )
    else:
        raise ValueError(f"family {family!r} has no clarification schema")

    if not all(used):
        missing = [qs[i] for i, u in enumerate(used) if not u]
        raise RuntimeError(f"{family}: open_questions without a control (must be 1:1): {missing!r}")
    controls.sort(key=lambda c: c["index"])
    return controls


def build_clarification_schema(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return the clarification schema for one drawing record (verbatim questions)."""
    base = map_prediction_record(record)
    if base.ready:
        raise ValueError("record is already ready=true; no clarification needed")
    family = base.geometry_family
    qs = list(base.open_questions)
    controls = _build_controls(record, family, qs)
    if [c["verbatim_question"] for c in controls] != qs:
        # controls are sorted by index and cover every question exactly once
        raise RuntimeError(f"{family}: control order does not match verbatim open_questions order")
    return {
        "schema_version": CLARIFY_SCHEMA_VERSION,
        "family": family,
        "part_type": base.spec_v2.get("part_type"),
        "title": base.spec_v2.get("title"),
        "readiness_policy": READINESS_POLICY,
        "open_questions_count": len(qs),
        "controls": controls,
    }


# ---------------------------------------------------------------------------
# Answer normalisation / validation
# ---------------------------------------------------------------------------
def _normalize_answer(control: Mapping[str, Any], raw: Any) -> Any:
    kind = control["kind"]
    if kind == "confirm":
        if raw is True or raw == "confirmed" or raw == "true" or raw == 1:
            return True
        if raw is False or raw in (None, "", "false"):
            return None
        raise ValueError(f"{control['id']}: invalid confirm answer {raw!r}")
    if kind == "numbers":
        if not isinstance(raw, Mapping):
            raise ValueError(f"{control['id']}: numbers answer must be an object of field->number")
        out: dict[str, float] = {}
        for f in control.get("fields") or []:
            v = _num(raw.get(f["name"]))
            if v is None:
                return None  # incomplete
            out[f["name"]] = v
        return out
    if kind == "choice":
        vals = {o["value"]: o for o in control.get("options") or []}
        choice = raw
        fields_in: Mapping[str, Any] = {}
        if isinstance(raw, Mapping):
            choice = raw.get("choice")
            fields_in = raw.get("fields") or {}
        if choice is None:
            return None
        if choice not in vals:
            raise ValueError(f"{control['id']}: unknown option {choice!r}")
        opt = vals[choice]
        if opt.get("requires_fields"):
            fields_out: dict[str, float] = {}
            for f in control.get("fields") or []:
                v = _num(fields_in.get(f["name"]))
                if v is None:
                    return None
                fields_out[f["name"]] = v
            return {"choice": choice, "fields": fields_out}
        return choice
    raise ValueError(f"unknown control kind {kind!r}")


def normalize_answers(schema: Mapping[str, Any], answers: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate + canonicalise answers; drop unanswered controls. Raises on invalid values."""
    answers = answers or {}
    if not isinstance(answers, Mapping):
        raise ValueError("answers must be an object control_id -> answer")
    out: dict[str, Any] = {}
    for control in schema["controls"]:
        cid = control["id"]
        if cid not in answers:
            continue
        norm = _normalize_answer(control, answers[cid])
        if norm is not None:
            out[cid] = norm
    return out


def answers_fingerprint(canonical_answers: Mapping[str, Any]) -> str:
    blob = json.dumps(canonical_answers, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Apply answers: build augmented inputs and re-run drawing_to_spec
# ---------------------------------------------------------------------------
def _clar_description(base_desc: str | None, markers: Mapping[str, str]) -> str:
    base = str(base_desc or "").strip()
    if not markers:
        return base
    clar = "clar:" + ";".join(f"{k}={markers[k]}" for k in sorted(markers))
    return (base + " | " + clar) if base else clar


def _build_augmented_inputs(
    record: Mapping[str, Any], schema: Mapping[str, Any], answers: Mapping[str, Any]
) -> dict[str, Any]:
    family = schema["family"]
    spec = copy.deepcopy(dict(record.get("spec") or {}))
    orig_params = [dict(p) for p in (spec.get("parameters") or []) if isinstance(p, Mapping)]
    base_desc = spec.get("part_description") or record.get("part_description") or ""
    markers: dict[str, str] = {}
    new_params: list[dict[str, Any]] = []
    dropped: list[str] = []

    def drop(name: str) -> None:
        nonlocal orig_params
        before = len(orig_params)
        orig_params = [p for p in orig_params if str(p.get("name", "")).strip().lower() != name]
        if len(orig_params) != before:
            dropped.append(name)

    if family == "heat_sink":
        sp = _param_value(record, "fin_spacing")
        thick = _param_value(record, "fin_thickness")
        th = _param_value(record, "total_height")
        bh = _param_value(record, "base_height")
        if "q0_total_height" in answers:
            if answers["q0_total_height"] == "excludes_base" and th is not None:
                new_params.append(
                    _uc_param(
                        "fin_height", th,
                        note=f"用户澄清：total_height={_fmt(th)} 仅为鳍片高、不含 {_fmt(bh)} mm 底板",
                        description="鳍片高度 Z（用户确认：总高不含底板）",
                    )
                )
        if "q1_fin_count" in answers:
            fc = answers["q1_fin_count"]["fin_count"]
            new_params.append(
                _uc_param(
                    "fin_count", fc,
                    note="用户确认鳍片数量（图纸 5×2 标注重数不被当作命名参数）",
                    description="鳍片数量（片）",
                    unit="count",
                )
            )
        if "q2_spacing_semantics" in answers and sp is not None:
            drop("fin_spacing")
            if answers["q2_spacing_semantics"] == "pitch":
                new_params.append(
                    _uc_param(
                        "fin_pitch", sp,
                        note=f"图纸 fin_spacing={_fmt(sp)}，用户确认语义 = 中心距 pitch（中心到中心）",
                        description="鳍片中心距 pitch（用户确认语义）",
                    )
                )
            else:
                new_params.append(
                    _uc_param(
                        "fin_gap", sp,
                        note=f"图纸 fin_spacing={_fmt(sp)}，用户确认语义 = 净间隙 gap（⇒ 中心距 = gap + 鳍片厚 {_fmt(thick)} = {_fmt((sp or 0) + (thick or 0))}）",
                        description="鳍片净间隙 gap（用户确认语义）",
                    )
                )
        if "q3_centered" in answers:
            markers["centered"] = "true" if answers["q3_centered"] == "centered" else "from_edge"
        if "q4_fin_length" in answers:
            fl = answers["q4_fin_length"]["fin_length"]
            new_params.append(
                _uc_param("fin_length", fl, note="用户确认鳍片长度 fin_length", description="单片鳍片长 X")
            )
        if "q5_orientation" in answers:
            markers["orient"] = answers["q5_orientation"]

    elif family == "enclosure":
        wt = _param_value(record, "wall_thickness")
        if "q0_top_type" in answers:
            markers["top"] = answers["q0_top_type"]
            if answers["q0_top_type"] == "closed" and wt is not None:
                new_params.append(
                    _uc_param(
                        "top_thickness", wt,
                        note=f"用户澄清：封闭（closed）壳体，顶壁厚 = wall_thickness = {_fmt(wt)}",
                        description="顶壁厚度 Z（封闭壳体 = wall_thickness）",
                    )
                )
            elif answers["q0_top_type"] == "open_top":
                new_params.append(
                    _uc_param(
                        "top_thickness", 0.0,
                        note="用户澄清：开口（open-top）壳体，顶部敞口（顶壁厚 0）",
                        description="顶壁厚度 Z（开口壳体 = 0）",
                    )
                )
        if "q1_bottom_thickness" in answers:
            bt = answers["q1_bottom_thickness"]["bottom_thickness"]
            new_params.append(
                _uc_param(
                    "bottom_thickness", bt,
                    note="用户澄清底板厚度 bottom_thickness" + (f"（= wall_thickness = {_fmt(wt)}）" if wt is not None and abs(bt - wt) < 1e-9 else ""),
                    description="底板厚度 Z（用户确认）",
                )
            )
        if "q2_holes_face" in answers:
            markers["holes"] = answers["q2_holes_face"]
        if "q3_cavity" in answers:
            markers["cavity"] = answers["q3_cavity"]

    elif family == "bridge_block":
        ln = _param_value(record, "length_overall")
        w = _param_value(record, "width_overall")
        cs = _param_value(record, "cutout_size")
        if "q0_cutout_center" in answers:
            a0 = answers["q0_cutout_center"]
            if a0 == "centered":
                markers["cutout"] = "centered"
                if ln is not None:
                    new_params.append(
                        _uc_param("cutout_x", ln / 2.0, note=f"用户确认槽居中：cutout_x = length/2 = {_fmt(ln)}/2 = {_fmt(ln / 2.0)}", description="通槽中心 X")
                    )
                if w is not None:
                    new_params.append(
                        _uc_param("cutout_y", w / 2.0, note=f"用户确认槽居中：cutout_y = width/2 = {_fmt(w)}/2 = {_fmt(w / 2.0)}", description="通槽中心 Y")
                    )
            elif isinstance(a0, Mapping) and a0.get("choice") == "custom":
                fx = a0.get("fields") or {}
                markers["cutout"] = "custom"
                new_params.append(_uc_param("cutout_x", float(fx["cutout_x"]), note="用户填写槽中心 cutout_x", description="通槽中心 X"))
                new_params.append(_uc_param("cutout_y", float(fx["cutout_y"]), note="用户填写槽中心 cutout_y", description="通槽中心 Y"))
        if "q1_cutout_shape" in answers:
            a1 = answers["q1_cutout_shape"]
            markers["shape"] = a1 if isinstance(a1, str) else str(a1)
            if a1 == "square_through_z" and cs is not None:
                new_params.append(
                    _uc_param("cutout_length", cs, note=f"用户确认 {_fmt(cs)}×{_fmt(cs)} 正方形通槽：cutout_length = cutout_size = {_fmt(cs)}", description="通槽长 X（正方形边长）")
                )
                new_params.append(
                    _uc_param("cutout_width", cs, note=f"用户确认 {_fmt(cs)}×{_fmt(cs)} 正方形通槽：cutout_width = cutout_size = {_fmt(cs)}", description="通槽宽 Y（正方形边长）")
                )
        if "q2_hole_coords" in answers:
            f2 = answers["q2_hole_coords"]
            for nm, desc in (
                ("hole_x1", "左列孔 X 坐标"),
                ("hole_x2", "右列孔 X 坐标"),
                ("hole_y1", "下排孔 Y 坐标"),
                ("hole_y2", "上排孔 Y 坐标"),
            ):
                new_params.append(_uc_param(nm, float(f2[nm]), note=f"用户填写通孔坐标 {nm}", description=desc))
        if "q3_bare_dims" in answers:
            markers["bare_dims"] = "bound"

    elif family == "bracket":
        t = _param_value(record, "thickness")
        if "q0_thickness" in answers:
            a0 = answers["q0_thickness"]
            drop("thickness")
            if a0 == "both_8" and t is not None:
                new_params.append(
                    _uc_param("base_thickness", t, note=f"用户澄清：两条 8 mm 厚度标注不区分先后，底板厚 = {_fmt(t)}", description="底板厚度 Z")
                )
                new_params.append(
                    _uc_param("plate_thickness", t, note=f"用户澄清：竖板厚 = {_fmt(t)}（与底板同厚）", description="竖板厚度 X")
                )
            elif isinstance(a0, Mapping) and a0.get("choice") == "custom":
                fx = a0.get("fields") or {}
                new_params.append(_uc_param("base_thickness", float(fx["base_thickness"]), note="用户填写底板厚度 base_thickness", description="底板厚度 Z"))
                new_params.append(_uc_param("plate_thickness", float(fx["plate_thickness"]), note="用户填写竖板厚度 plate_thickness", description="竖板厚度 X"))
        if "q1_hole_faces" in answers:
            markers["faces"] = answers["q1_hole_faces"]
        if "q2_hole_positions" in answers:
            f2 = answers["q2_hole_positions"]
            for nm, desc in (
                ("hole_x1", "底板左孔 X 坐标"),
                ("hole_x2", "底板右孔 X 坐标"),
                ("hole_y", "底板孔 Y 坐标"),
                ("upper_hole_z", "竖板孔中心 Z"),
                ("upper_hole_y1", "竖板孔 1 的 Y 坐标"),
                ("upper_hole_y2", "竖板孔 2 的 Y 坐标"),
                ("total_height", "竖板总高 Z（含底板）"),
            ):
                new_params.append(_uc_param(nm, float(f2[nm]), note=f"用户填写 {nm}", description=desc))
        if "q3_bare_dims" in answers:
            markers["bare_dims"] = "bound"
    else:
        raise ValueError(f"family {family!r} has no clarification schema")

    spec["parameters"] = orig_params + new_params
    desc = _clar_description(base_desc, markers)
    spec["part_description"] = desc
    aug = copy.deepcopy(dict(record))
    aug["spec"] = spec
    aug["part_description"] = desc
    return {
        "augmented_record": aug,
        "user_param_names": [p["name"] for p in new_params],
        "dropped_params": dropped,
        "markers": markers,
    }


# ---------------------------------------------------------------------------
# Outcome helpers
# ---------------------------------------------------------------------------
def _param_rows(spec_v2: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for p in spec_v2.get("parameters") or []:
        if not isinstance(p, Mapping):
            continue
        prov = p.get("provenance") or (
            "derived" if p.get("derived") else ("user_clarification" if p.get("source") == "user_clarification" else "drawing")
        )
        rows.append(
            {
                "name": p.get("name"),
                "value": p.get("value"),
                "unit": p.get("unit"),
                "description": p.get("description") or "",
                "provenance": prov,
                "provenance_label": p.get("provenance_label") or PROVENANCE_LABELS.get(prov, prov),
                "source": p.get("source") or "",
                "confirmed": bool(p.get("confirmed")),
                "derived": bool(p.get("derived")),
                "derivation": p.get("derivation"),
                "clarification_note": p.get("clarification_note"),
            }
        )
    return rows


def _provenance_summary(spec_v2: Mapping[str, Any]) -> dict[str, Any]:
    prov = spec_v2.get("provenance") or {}
    return {
        "drawing": list(prov.get("drawing") or []),
        "user_clarification": list(prov.get("user_clarification") or []),
        "derived": list(prov.get("derived") or []),
        "labels": dict(PROVENANCE_LABELS),
    }


def _mesh_summary(mesh: Mapping[str, Any], file: str | None) -> dict[str, Any]:
    return {
        "file": file,
        "triangles": mesh.get("triangles"),
        "vertices": mesh.get("vertices"),
        "mesh_volume_mm3": mesh.get("mesh_volume_mm3"),
        "mesh_bbox_mm": mesh.get("mesh_bbox_mm"),
        "stl_bytes": mesh.get("stl_bytes"),
        "stl_sha256": mesh.get("stl_sha256"),
    }


def _sanitize_id(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(s))


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def apply_answers(
    record: Mapping[str, Any],
    answers: Mapping[str, Any] | None,
    *,
    build: bool = True,
    sandbox_config: Any | None = None,
    artifact_dir: str | Path | None = None,
    mesh_file: str | None = None,
) -> dict[str, Any]:
    """Apply (partial or complete) user answers to one drawing record.

    Returns a JSON-serialisable outcome dict.  When ``ready`` is false there is
    never a spec_v1 / build / mesh — only the remaining verbatim questions.
    """
    schema = build_clarification_schema(record)
    family = schema["family"]
    controls = schema["controls"]
    base = map_prediction_record(record)
    canonical = normalize_answers(schema, answers)
    unanswered = [c for c in controls if c["id"] not in canonical]

    outcome: dict[str, Any] = {
        "schema_version": CLARIFY_SCHEMA_VERSION,
        "family": family,
        "readiness_policy": READINESS_POLICY,
        "answers": canonical,
        "answered_control_ids": [c["id"] for c in controls if c["id"] in canonical],
        "remaining_control_ids": [c["id"] for c in unanswered],
        "total_controls": len(controls),
        "answered_count": len(canonical),
        "remaining_count": len(unanswered),
        "ready": False,
        "status": "incomplete",
        "open_questions": [c["verbatim_question"] for c in unanswered],
        "provenance": None,
        "parameters": [],
        "derived_items": [],
        "spec_v2": None,
        "spec_v1": None,
        "build": None,
        "mesh": None,
        "mesh_summary": None,
        "notes": [],
    }

    augmented = _build_augmented_inputs(record, schema, canonical)
    aug_record = augmented["augmented_record"]
    res = map_prediction_record(aug_record)
    outcome["mapper_ready_with_current_answers"] = bool(res.ready)
    outcome["dropped_params"] = augmented["dropped_params"]

    if unanswered:
        # Still re-ran drawing_to_spec on the partial answers (diagnostic only);
        # the session gate keeps ready=false until EVERY verbatim question is answered.
        outcome["notes"].append(
            "部分回答：仍缺 %d / %d 条 open_questions 的明确回答 → ready=false，未生成任何几何（无 spec_v1 / 无 build123d / 无网格）。"
            % (len(unanswered), len(controls))
        )
        return outcome

    # ---- all controls answered: mapper verdict -----------------------------
    if not res.ready or res.spec_v1 is None:
        outcome["status"] = "rejected_by_mapper"
        outcome["open_questions"] = list(res.open_questions)
        outcome["provenance"] = _provenance_summary(res.spec_v2)
        outcome["parameters"] = _param_rows(res.spec_v2)
        outcome["derived_items"] = list(res.derived_items or [])
        outcome["spec_v2"] = res.spec_v2
        outcome["notes"].append("全部 open_questions 已回答，但重跑 drawing_to_spec 后唯一性门禁仍拒绝：该答案组合不能唯一确定几何。")
        return outcome

    spec_v2 = res.spec_v2
    spec_v1 = res.spec_v1
    outcome["provenance"] = _provenance_summary(spec_v2)
    outcome["parameters"] = _param_rows(spec_v2)
    outcome["derived_items"] = list(res.derived_items or [])
    outcome["spec_v2"] = spec_v2

    # provenance guard: every parameter supplied by an answer must be tagged user_clarification
    by_name = {p["name"]: p for p in outcome["parameters"]}
    labelled_user = {p["name"] for p in outcome["parameters"] if p["provenance"] == "user_clarification"}
    for nm in augmented["user_param_names"]:
        if nm in by_name and nm not in labelled_user:
            raise RuntimeError(f"provenance guard: user-supplied parameter {nm!r} is not labelled user_clarification")

    structural, sem = validate_spec(spec_v1)
    validate_ok = bool(not structural and sem.ok and not sem.blocks_codegen)

    build_out: dict[str, Any] = {
        "validate_spec_ok": validate_ok,
        "validate_spec_structural_errors": list(structural),
        "validate_spec_semantic_errors": [f"[{e.code}] {e.path}: {e.message}" for e in sem.errors],
        "build_pass": False,
        "build_ok": False,
        "step_ok": False,
        "gates": {},
        "bbox_mm": None,
        "volume_mm3": None,
        "solid_count": None,
        "shape_valid": None,
        "shells_manifold": None,
        "script_sha256": None,
        "model_volume_mm3": None,
        "error": None,
    }
    outcome["spec_v1"] = spec_v1

    if not validate_ok:
        outcome["status"] = "invalid_spec"
        outcome["build"] = build_out
        outcome["build"]["error"] = "validate_spec failed"
        outcome["open_questions"] = []
        outcome["notes"].append("validate_spec(v1) 未通过 → 不进入 build123d 沙箱。")
        return outcome

    l3mod = _load_l3_module()
    from ais.sandbox import SandboxConfig

    cfg = sandbox_config or SandboxConfig(wall_seconds=60.0, cpu_seconds=40)
    if not build:
        script = l3mod.generate_build123d_script(spec_v1)
        build_out["script_sha256"] = hashlib.sha256(script.encode("utf-8")).hexdigest()
        outcome["build"] = build_out
        outcome["ready"] = True
        outcome["status"] = "clarified_ready_dryrun"
        outcome["open_questions"] = []
        outcome["notes"].append("dry-run：仅重跑 drawing_to_spec + validate_spec，未执行 build123d 沙箱。")
        return outcome

    from ais.pipeline import run_part

    script = l3mod.generate_build123d_script(spec_v1)
    build_out["script_sha256"] = hashlib.sha256(script.encode("utf-8")).hexdigest()

    import tempfile

    tmp_ctx = None
    if artifact_dir is None:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="ais-clarify-")
        adir = Path(tmp_ctx.name) / _sanitize_id(f"{family}-{canonical.get('q0', '')}")
    else:
        adir = Path(artifact_dir)
    adir.mkdir(parents=True, exist_ok=True)
    try:
        runres = run_part(spec_v1, script, artifact_dir=adir, sandbox_config=cfg)
        build_ok = bool(runres.build.get("ok"))
        step_ok = bool(runres.step_validation and runres.step_validation.get("ok"))
        gates = {str(c.get("id")): c.get("status") for c in runres.checks}
        gate_fail = [cid for cid in ("C1", "C2", "C3", "C4") if gates.get(cid) != "pass"]
        build_pass = bool(build_ok and step_ok and not gate_fail)
        m = runres.measurement or {}
        build_out.update(
            {
                "build_pass": build_pass,
                "build_ok": build_ok,
                "step_ok": step_ok,
                "gates": gates,
                "bbox_mm": [round(float(x), 6) for x in (m.get("bbox_size") or [])] or None,
                "volume_mm3": round(float(m["volume"]), 6) if m.get("volume") is not None else None,
                "solid_count": m.get("solid_count"),
                "shape_valid": m.get("shape_valid"),
                "shells_manifold": m.get("shells_manifold"),
                "model_volume_mm3": runres.build.get("model_volume"),
                "error": None
                if build_pass
                else (runres.build.get("message") or runres.build.get("error_code") or "gate failure"),
            }
        )
        outcome["build"] = build_out
        if not build_ok or not runres.build.get("stl_path"):
            outcome["status"] = "build_failed"
            outcome["notes"].append(f"build123d 沙箱构建失败：{build_out['error']}")
            return outcome
        stl_path = Path(runres.build["stl_path"])
        stl_bytes = stl_path.read_bytes()
        mesh = stl_to_indexed_mesh(stl_bytes)
        mesh["stl_sha256"] = hashlib.sha256(stl_bytes).hexdigest()
        mesh_doc = {
            "schema": "ais-webui-v2-mesh-v1",
            "family": family,
            "unit": "mm",
            "source": "part.stl binary STL written by build123d 0.15.0 inside the ais sandbox (ais.pipeline.run_part)",
            "triangles": mesh["triangles"],
            "vertices": mesh["vertices"],
            "bbox_mm": mesh["mesh_bbox_mm"],
            "mesh_volume_mm3": mesh["mesh_volume_mm3"],
            "stl_sha256": mesh["stl_sha256"],
            "positions": mesh["positions"],
            "indices": mesh["indices"],
        }
        outcome["mesh"] = mesh_doc
        outcome["mesh_summary"] = _mesh_summary(mesh, mesh_file)
        outcome["ready"] = True
        outcome["status"] = "clarified_ready"
        outcome["open_questions"] = []
        outcome["notes"].append("全部 open_questions 已回答 → drawing_to_spec ready=true → validate_spec ✓ → build123d 0.15 沙箱真实建模 → C1–C4。")
        return outcome
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()
