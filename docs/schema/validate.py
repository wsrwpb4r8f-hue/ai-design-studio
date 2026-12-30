#!/usr/bin/env python3
"""PartSpec v1.0 校验脚本（结构层 JSON Schema + 语义校验层 + 负例自测）。

用法：
    python3 docs/schema/validate.py                      # 校验正例 + 跑内置正/负例自测
    python3 docs/schema/validate.py path/to/spec.json    # 只校验给定文件

关于校验实现（如实标明）：
- 本仓库当前沙盒**未安装** `jsonschema` 库，且本阶段不安装任何软件（安装软件属审批红线）。
- 因此脚本内置了一个**轻量级 JSON Schema Draft 2020-12 子集校验器**，精确覆盖
  `part_spec.v1.schema.json` 用到的关键字：type / const / enum / pattern / minLength /
  maxLength / minimum / maximum / exclusiveMinimum / items / minItems / maxItems /
  uniqueItems / properties / required / additionalProperties / $ref（本地 #/$defs/）/
  oneOf / allOf / if-then。
- 若运行环境装有 `jsonschema`（>=4.x），脚本会优先用官方的 Draft202012Validator 做结构校验，
  两套结构校验的结论应一致。
- 结构校验之后必须再跑语义校验层（`docs/ARCHITECTURE.md` §3.1.2）：唯一性、引用完整性、
  数值范围、几何约束、critical 未确认阻断逻辑；这些规则 JSON Schema 本身查不了。
"""

from __future__ import annotations

import copy
import json
import math
import re
import sys
from pathlib import Path

try:  # 优先用官方实现（本沙盒未安装，走内置轻量校验）
    import jsonschema  # type: ignore

    HAVE_JSONSCHEMA = True
except Exception:  # pragma: no cover
    HAVE_JSONSCHEMA = False

HERE = Path(__file__).resolve().parent
SCHEMA_PATH = HERE / "part_spec.v1.schema.json"
DEFAULT_EXAMPLE = HERE / "examples" / "mounting_plate.v1.json"

EPS = 1e-9


# ---------------------------------------------------------------------------
# 轻量 JSON Schema Draft 2020-12 子集校验器（仅覆盖本 schema 用到的关键字）
# ---------------------------------------------------------------------------
def _json_equal(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    return type(a) is type(b) and a == b


def _type_ok(instance, t: str) -> bool:
    if t == "object":
        return isinstance(instance, dict)
    if t == "array":
        return isinstance(instance, list)
    if t == "string":
        return isinstance(instance, str)
    if t == "boolean":
        return isinstance(instance, bool)
    if t == "number":
        return isinstance(instance, (int, float)) and not isinstance(instance, bool)
    if t == "integer":
        if isinstance(instance, bool):
            return False
        if isinstance(instance, int):
            return True
        return isinstance(instance, float) and instance.is_integer()
    if t == "null":
        return instance is None
    return True


def _resolve_ref(ref: str, root: dict):
    if not ref.startswith("#/"):
        raise ValueError(f"仅支持本地 $ref，收到: {ref}")
    node = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def lightweight_validate(instance, schema: dict, root: dict, path: str = "$") -> list[str]:
    """返回错误信息列表；空列表表示通过。"""
    if "$ref" in schema:
        return lightweight_validate(instance, _resolve_ref(schema["$ref"], root), root, path)

    errs: list[str] = []

    if "type" in schema and not _type_ok(instance, schema["type"]):
        return [f"{path}: 类型应为 {schema['type']}，实际为 {type(instance).__name__}"]
    if "const" in schema and not _json_equal(instance, schema["const"]):
        return [f"{path}: 必须等于常量 {schema['const']!r}，实际为 {instance!r}"]
    if "enum" in schema and not any(_json_equal(instance, e) for e in schema["enum"]):
        errs.append(f"{path}: 值 {instance!r} 不在枚举 {schema['enum']} 中")

    for sub in schema.get("allOf", []):
        errs.extend(lightweight_validate(instance, sub, root, path))

    if "oneOf" in schema:
        matches = []
        for i, sub in enumerate(schema["oneOf"]):
            if not lightweight_validate(instance, sub, root, path):
                matches.append(i)
        if len(matches) != 1:
            errs.append(f"{path}: oneOf 必须恰好匹配 1 个分支，实际匹配 {len(matches)} 个")

    if "if" in schema:
        if not lightweight_validate(instance, schema["if"], root, path):
            if "then" in schema:
                errs.extend(lightweight_validate(instance, schema["then"], root, path))

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errs.append(f"{path}: 字符串长度 < minLength({schema['minLength']})")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errs.append(f"{path}: 字符串长度 > maxLength({schema['maxLength']})")
        if "pattern" in schema and re.search(schema["pattern"], instance) is None:
            errs.append(f"{path}: 不匹配 pattern {schema['pattern']!r}")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errs.append(f"{path}: 值 {instance} < minimum({schema['minimum']})")
        if "maximum" in schema and instance > schema["maximum"]:
            errs.append(f"{path}: 值 {instance} > maximum({schema['maximum']})")
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            errs.append(f"{path}: 值 {instance} <= exclusiveMinimum({schema['exclusiveMinimum']})")

    if isinstance(instance, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in instance:
                errs.append(f"{path}: 缺少必填字段 {req!r}")
        for key, val in instance.items():
            if key in props:
                errs.extend(lightweight_validate(val, props[key], root, f"{path}.{key}"))
            elif schema.get("additionalProperties") is False:
                errs.append(f"{path}: 不允许的额外字段 {key!r}（additionalProperties: false）")
            elif isinstance(schema.get("additionalProperties"), dict):
                errs.extend(
                    lightweight_validate(val, schema["additionalProperties"], root, f"{path}.{key}")
                )

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errs.append(f"{path}: 数组元素数 {len(instance)} < minItems({schema['minItems']})")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errs.append(f"{path}: 数组元素数 {len(instance)} > maxItems({schema['maxItems']})")
        if schema.get("uniqueItems"):
            seen = []
            for item in instance:
                if any(_json_equal(item, s) for s in seen):
                    errs.append(f"{path}: 数组元素必须唯一（uniqueItems）")
                    break
                seen.append(item)
        if "items" in schema:
            for i, item in enumerate(instance):
                errs.extend(lightweight_validate(item, schema["items"], root, f"{path}[{i}]"))

    return errs


def schema_errors(instance, schema: dict) -> list[str]:
    """结构层校验：优先官方 jsonschema，否则内置轻量校验器。"""
    if HAVE_JSONSCHEMA:
        validator = jsonschema.Draft202012Validator(schema)
        out = []
        for e in validator.iter_errors(instance):
            loc = "$" + "".join(f"[{p!r}]" for p in e.absolute_path)
            out.append(f"{loc}: {e.message}")
        return out
    return lightweight_validate(instance, schema, schema, "$")


# ---------------------------------------------------------------------------
# 语义校验层（JSON Schema 查不了，规则见 docs/ARCHITECTURE.md §3.1.2）
# ---------------------------------------------------------------------------
class SemResult:
    def __init__(self):
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.blocked_codegen = False

    def add(self, code: str, msg: str):
        self.errors.append(f"[{code}] {msg}")

    def warn(self, code: str, msg: str):
        self.warnings.append(f"[{code}] {msg}")


def _vref_resolve(vref: dict, params: dict, where: str, res: SemResult):
    """ValueRef -> (float, 引用的参数名或 None)；失败返回 (None, None)。"""
    if not isinstance(vref, dict):
        res.add("UNRESOLVED_VALUE", f"{where}: 不是 ValueRef 对象")
        return None, None
    if "param" in vref:
        name = vref["param"]
        if name not in params:
            res.add("DANGLING_REF", f"{where}: 引用了不存在的参数 {name!r}")
            return None, None
        return float(params[name]["value"]), name
    if "literal" in vref:
        return float(vref["literal"]), None
    res.add("UNRESOLVED_VALUE", f"{where}: ValueRef 既无 param 也无 literal")
    return None, None


def semantic_validate(doc: dict, part_checks: bool = True) -> SemResult:
    res = SemResult()
    params = {p["name"]: p for p in doc.get("parameters", [])}
    constraints = {c["id"]: c for c in doc.get("constraints", [])}
    features = doc.get("features", [])
    assumptions = doc.get("assumptions", [])
    questions = doc.get("open_questions", [])

    # S1 唯一性 ------------------------------------------------------------
    def _uniq(items, key, label):
        seen = set()
        for it in items:
            k = it.get(key)
            if k in seen:
                res.add("DUPLICATE_ID", f"{label} 中 {key}={k!r} 重复")
            seen.add(k)

    _uniq(doc.get("parameters", []), "name", "parameters")
    _uniq(features, "id", "features")
    _uniq(doc.get("constraints", []), "id", "constraints")
    _uniq(assumptions, "id", "assumptions")
    _uniq(questions, "id", "open_questions")
    feature_ids = {f.get("id") for f in features}
    assumption_ids = {a.get("id") for a in assumptions}

    # S4 数值范围 & S11 source/confirmed 口径 --------------------------------
    for p in doc.get("parameters", []):
        name = p["name"]
        if p["min"] >= p["max"]:
            res.add("BAD_RANGE", f"参数 {name}: min({p['min']}) >= max({p['max']})")
        if not (p["min"] - EPS <= p["value"] <= p["max"] + EPS):
            res.add(
                "VALUE_OUT_OF_RANGE",
                f"参数 {name}: value={p['value']} 不在 [{p['min']}, {p['max']}] 内",
            )
        if p["source"] == "user" and not p["confirmed"]:
            res.add("CONFIRMATION_INCONSISTENT", f"参数 {name}: source=user 必须 confirmed=true")
        if p["source"] == "ai_default" and p["confirmed"]:
            res.add(
                "CONFIRMATION_INCONSISTENT",
                f"参数 {name}: 用户确认后的默认值必须转 source=user 且 confirmed=true",
            )
        if (
            p["source"] == "ai_default"
            and p["criticality"] == "secondary"
            and not p["confirmed"]
        ):
            res.warn("AI_DEFAULT_USED", f"次要参数 {name}={p['value']}{p['unit']} 采用 AI 默认值（留痕）")

    for c in doc.get("constraints", []):
        if c["source"] == "user" and not c["confirmed"]:
            res.add("CONFIRMATION_INCONSISTENT", f"约束 {c['id']}: source=user 必须 confirmed=true")
        if c["source"] == "ai_default" and c["confirmed"]:
            res.add(
                "CONFIRMATION_INCONSISTENT",
                f"约束 {c['id']}: 用户确认后的默认值必须转 source=user 且 confirmed=true",
            )
        if c["source"] == "ai_default" and not c["confirmed"]:
            res.warn("AI_DEFAULT_USED", f"约束 {c['id']}={c['value']}{c['unit']} 采用 AI 默认值（留痕）")

    # S2 引用存在 / S3 单位一致 / 特征解析 -----------------------------------
    def _param_unit(name: str, where: str, expect: str):
        if name not in params:
            res.add("DANGLING_REF", f"{where}: 引用了不存在的参数 {name!r}")
            return None
        p = params[name]
        if p["unit"] != expect:
            res.add("UNIT_MISMATCH", f"{where}: 参数 {name!r} 单位应为 {expect}，实际 {p['unit']}")
        return p

    # 解析基体尺寸（第一个 box / 第一个 cylinder 或 tube）
    base_box = None
    base_cyl = None
    for f in features:
        ftype = f.get("type")
        fp = f.get("params", {})
        if ftype == "box" and base_box is None:
            L, _ = _vref_resolve(fp.get("length"), params, f"{f['id']}.params.length", res)
            W, _ = _vref_resolve(fp.get("width"), params, f"{f['id']}.params.width", res)
            H, _ = _vref_resolve(fp.get("height"), params, f"{f['id']}.params.height", res)
            if None not in (L, W, H):
                base_box = {"L": L, "W": W, "H": H, "id": f["id"]}
        elif ftype in ("cylinder", "tube") and base_cyl is None:
            D, _ = _vref_resolve(fp.get("outer_diameter" if ftype == "tube" else "diameter"), params, f"{f['id']}.outer_diameter", res)
            H, _ = _vref_resolve(fp.get("height"), params, f"{f['id']}.height", res)
            inner = None
            if ftype == "tube":
                inner, _ = _vref_resolve(fp.get("inner_diameter"), params, f"{f['id']}.inner_diameter", res)
            if None not in (D, H):
                base_cyl = {"D": D, "H": H, "inner": inner, "id": f["id"]}
        # 解析所有 ValueRef（确保所有引用都存在）
        for k, v in (fp or {}).items():
            if isinstance(v, dict):
                _vref_resolve(v, params, f"{f['id']}.params.{k}", res)

    # 几何约束 -----------------------------------------------------------
    holes: list[dict] = []  # {"x","y","d","feature"}

    for f in features:
        ftype = f.get("type")
        fp = f.get("params", {})
        fid = f.get("id")
        pos = f.get("positions")

        if ftype == "corner_fillet":
            r, _ = _vref_resolve(fp.get("radius"), params, f"{fid}.params.radius", res)
            if r is not None and base_box:
                limit = 0.5 * min(base_box["L"], base_box["W"])
                if r > limit + EPS:
                    res.add(
                        "FILLET_TOO_LARGE",
                        f"{fid}: 圆角半径 {r} > min(length,width)/2 = {limit}",
                    )

        if ftype in ("through_hole", "counterbored_hole", "through_slot"):
            if ftype == "through_slot":
                d_len, _ = _vref_resolve(fp.get("length"), params, f"{fid}.params.length", res)
                d_wid, _ = _vref_resolve(fp.get("width"), params, f"{fid}.params.width", res)
                d = max(d_len or 0.0, d_wid or 0.0)
            else:
                d, _ = _vref_resolve(fp.get("diameter"), params, f"{fid}.params.diameter", res)
                if ftype == "counterbored_hole":
                    cb_d, _ = _vref_resolve(fp.get("counterbore_diameter"), params, f"{fid}.params.counterbore_diameter", res)
                    cb_depth, _ = _vref_resolve(fp.get("counterbore_depth"), params, f"{fid}.params.counterbore_depth", res)
                    if cb_d is not None:
                        if d is not None and cb_d <= d:
                            res.add("HOLE_TOO_LARGE", f"{fid}: 沉孔直径 {cb_d} 必须 > 通孔直径 {d}")
                        d = max(d or 0.0, cb_d)
            if d is None or not isinstance(pos, dict):
                continue
            kind = pos.get("kind")

            if kind == "corners":
                if not base_box:
                    res.add("UNRESOLVED_VALUE", f"{fid}: corners 位置需要 box 基体")
                    continue
                inset_p = _param_unit(pos.get("inset_param"), f"{fid}.positions.inset_param", "mm")
                if not inset_p:
                    continue
                inset = float(inset_p["value"])
                L, W = base_box["L"], base_box["W"]
                if d >= min(L, W) - EPS:
                    res.add("HOLE_TOO_LARGE", f"{fid}: 孔径/槽宽 {d} 不小于基体较小边 {min(L, W)}")
                if inset < d / 2 - EPS:
                    res.add("HOLE_OUT_OF_BOUNDS", f"{fid}: inset={inset} < d/2={d / 2}")
                if 2 * inset + d > min(L, W) + EPS:
                    res.add(
                        "HOLE_OUT_OF_BOUNDS",
                        f"{fid}: 2*hole_inset + hole_d = {2 * inset + d} > min(length,width) = {min(L, W)}",
                    )
                for cx, cy in [(inset, inset), (L - inset, inset), (inset, W - inset), (L - inset, W - inset)]:
                    holes.append({"x": cx, "y": cy, "d": d, "feature": fid})

            elif kind == "polar_array":
                pcd_p = _param_unit(pos.get("pcd_param"), f"{fid}.positions.pcd_param", "mm")
                ang_p = _param_unit(pos.get("start_angle_param"), f"{fid}.positions.start_angle_param", "deg")
                count = int(pos.get("count", 0))
                if not pcd_p or not ang_p:
                    continue
                pcd = float(pcd_p["value"])
                start = float(ang_p["value"])
                if base_cyl:
                    outer = base_cyl["D"]
                    if pcd + d > outer + EPS:
                        res.add("HOLE_OUT_OF_BOUNDS", f"{fid}: pcd + hole_d = {pcd + d} > 外径 {outer}")
                    if pcd - d < -EPS:
                        res.add("HOLE_OUT_OF_BOUNDS", f"{fid}: pcd - hole_d < 0")
                    if base_cyl.get("inner") is not None and pcd - d < base_cyl["inner"] - EPS:
                        res.add(
                            "HOLE_OUT_OF_BOUNDS",
                            f"{fid}: 孔内缘 {pcd - d} 侵入中心孔 {base_cyl['inner']}",
                        )
                elif base_box:
                    if pcd + d > min(base_box["L"], base_box["W"]) + EPS:
                        res.add("HOLE_TOO_LARGE", f"{fid}: pcd + hole_d 超过基体较小边")
                if count >= 2:
                    chord = pcd * math.sin(math.pi / count)
                    if chord < d - EPS:
                        res.add("HOLE_OVERLAP", f"{fid}: 相邻孔中心距 {chord:.3f} < 孔径 {d}")
                for i in range(count):
                    a = math.radians(start) + 2 * math.pi * i / count
                    holes.append({"x": pcd / 2 * math.cos(a), "y": pcd / 2 * math.sin(a), "d": d, "feature": fid})

            elif kind == "explicit_xy":
                if not base_box:
                    res.add("UNRESOLVED_VALUE", f"{fid}: explicit_xy 位置需要 box 基体")
                    continue
                L, W = base_box["L"], base_box["W"]
                for i, pt in enumerate(pos.get("points", [])):
                    cx, _ = _vref_resolve(pt.get("x"), params, f"{fid}.points[{i}].x", res)
                    cy, _ = _vref_resolve(pt.get("y"), params, f"{fid}.points[{i}].y", res)
                    if cx is None or cy is None:
                        continue
                    if d >= min(L, W) - EPS:
                        res.add("HOLE_TOO_LARGE", f"{fid}: 孔径/槽宽 {d} 不小于基体较小边 {min(L, W)}")
                    if cx < d / 2 - EPS or cx > L - d / 2 + EPS or cy < d / 2 - EPS or cy > W - d / 2 + EPS:
                        res.add("HOLE_OUT_OF_BOUNDS", f"{fid}: 孔中心 ({cx},{cy}) 距边 < d/2={d / 2}")
                    holes.append({"x": cx, "y": cy, "d": d, "feature": fid})

            elif kind == "linear_array":
                # 仅 box_array 使用；孔特征不应使用
                continue

    # S8 无重叠孔 ----------------------------------------------------------
    for i in range(len(holes)):
        for j in range(i + 1, len(holes)):
            a, b = holes[i], holes[j]
            dist = math.hypot(a["x"] - b["x"], a["y"] - b["y"])
            need = (a["d"] + b["d"]) / 2
            if dist < need - EPS:
                res.add(
                    "HOLE_OVERLAP",
                    f"{a['feature']} 与 {b['feature']} 孔重叠：中心距 {dist:.3f} < {need:.3f}",
                )

    # assumptions.affects 引用存在 ------------------------------------------
    for a in assumptions:
        for ref in a.get("affects", []):
            if ref not in params and ref not in constraints and ref not in feature_ids:
                res.add("DANGLING_REF", f"assumption {a['id']}: affects 引用 {ref!r} 不存在")

    # open_questions 引用存在 ------------------------------------------------
    target_pool = {"parameter": set(params), "constraint": set(constraints), "assumption": assumption_ids}
    for q in questions:
        pool = target_pool.get(q.get("target_kind"), set())
        if q.get("target_id") not in pool:
            res.add(
                "DANGLING_REF",
                f"open_question {q['id']}: target {q['target_kind']}:{q['target_id']!r} 不存在",
            )

    # S10 critical 未确认阻断 + S11 resolved 一致性 ---------------------------
    for p in doc.get("parameters", []):
        name = p["name"]
        if p["source"] == "ai_default" and p["criticality"] == "critical" and not p["confirmed"]:
            linked = [
                q
                for q in questions
                if q.get("target_kind") == "parameter"
                and q.get("target_id") == name
                and q.get("blocking") is True
                and q.get("status") == "open"
            ]
            if not linked:
                res.add(
                    "MISSING_OPEN_QUESTION",
                    f"参数 {name}: critical 的 ai_default 未确认，但 open_questions 中没有对应的 blocking open 问题",
                )
            else:
                res.blocked_codegen = True

    for q in questions:
        if q.get("status") == "resolved" and q.get("target_kind") == "parameter":
            tgt = params.get(q.get("target_id"))
            if tgt is not None and not tgt.get("confirmed"):
                res.add(
                    "CONFIRMATION_INCONSISTENT",
                    f"open_question {q['id']} 已 resolved，但目标参数 {tgt['name']} 仍 confirmed=false",
                )

    return res


# ---------------------------------------------------------------------------
# 自测夹具
# ---------------------------------------------------------------------------
def _flange_fixture() -> dict:
    def p(name, value, unit, lo, hi, desc, crit="critical"):
        return {
            "name": name,
            "value": value,
            "unit": unit,
            "min": lo,
            "max": hi,
            "description": desc,
            "source": "user",
            "confirmed": True,
            "criticality": crit,
        }

    return {
        "schema_version": "1.0",
        "part_type": "flange",
        "title": "圆形法兰",
        "summary": "Ø120×12 法兰，中心 Ø40 通孔，6×Ø10 螺栓孔均布在 Ø90 分度圆上，起始角 0°",
        "parameters": [
            p("outer_d", 120, "mm", 10, 500, "法兰外径"),
            p("thickness", 12, "mm", 1, 100, "法兰厚"),
            p("bore_d", 40, "mm", 1, 200, "中心通孔直径"),
            p("bolt_d", 10, "mm", 1, 30, "螺栓孔直径"),
            p("bolt_pcd", 90, "mm", 10, 400, "分度圆直径"),
            p("start_angle", 0, "deg", -360, 360, "首个螺栓孔起始角"),
        ],
        "constraints": [
            {
                "id": "slender",
                "kind": "max_aspect_ratio",
                "value": 5,
                "unit": "ratio",
                "source": "ai_default",
                "confirmed": False,
            }
        ],
        "features": [
            {
                "id": "F1",
                "type": "tube",
                "params": {
                    "outer_diameter": {"param": "outer_d"},
                    "inner_diameter": {"param": "bore_d"},
                    "height": {"param": "thickness"},
                },
            },
            {
                "id": "F2",
                "type": "through_hole",
                "params": {"diameter": {"param": "bolt_d"}},
                "positions": {
                    "kind": "polar_array",
                    "count": 6,
                    "pcd_param": "bolt_pcd",
                    "start_angle_param": "start_angle",
                },
            },
        ],
        "assumptions": [
            {"id": "A1", "text": "默认长细比上限 5", "source": "ai_default", "affects": ["slender"]}
        ],
        "open_questions": [],
    }


def _mut(fn):
    def _wrap(base):
        d = copy.deepcopy(base)
        fn(d)
        return d

    return _wrap


def _set_param(doc, name, **kw):
    for p in doc["parameters"]:
        if p["name"] == name:
            p.update(kw)
            return
    raise KeyError(name)


def _feature(doc, fid):
    for f in doc["features"]:
        if f["id"] == fid:
            return f
    raise KeyError(fid)


def run_selftest(schema: dict, example: dict) -> int:
    failures = 0

    def check(label, ok, detail=""):
        nonlocal failures
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {label}" + (f" — {detail}" if detail else ""))
        if not ok:
            failures += 1

    # 1) 正例
    se = schema_errors(example, schema)
    check("正例 mounting_plate.v1.json 结构校验通过", not se, "; ".join(se[:3]))
    if se:
        return failures
    sem = semantic_validate(example)
    check("正例 语义校验通过且不阻塞代码生成", not sem.errors and not sem.blocked_codegen, "; ".join(sem.errors[:3]))

    # 2) 含 deg / polar_array / ratio 约束的正例
    flange = _flange_fixture()
    se = schema_errors(flange, schema)
    check("正例2 flange(deg + polar_array + ratio) 结构校验通过", not se, "; ".join(se[:3]))
    sem = semantic_validate(flange)
    check("正例2 语义校验通过", not sem.errors, "; ".join(sem.errors[:3]))

    # 3) 负例（结构层）
    schema_cases = [
        ("顶层多余字段被拒（additionalProperties: false）", _mut(lambda d: d.update({"units": "mm"})), "额外字段"),
        ("unit 不在 mm|deg 枚举被拒", _mut(lambda d: _set_param(d, "length", unit="cm")), "枚举"),
        ("缺少 confirmed 被拒", _mut(lambda d: d["parameters"][0].pop("confirmed")), "缺少必填字段"),
        ("缺少 criticality 被拒", _mut(lambda d: d["parameters"][0].pop("criticality")), "缺少必填字段"),
        ("features.params 用字符串列表被拒", _mut(lambda d: _feature(d, "F2").update({"params": ["hole_d"]})), "oneOf"),
        ("positions 用自由字符串被拒", _mut(lambda d: _feature(d, "F2").update({"positions": "corners@hole_inset"})), "oneOf"),
        ("ValueRef 额外字段被拒", _mut(lambda d: _feature(d, "F2")["params"].update({"diameter": {"param": "hole_d", "x": 1}})), "oneOf"),
        ("min_wall 的 unit=ratio 被拒（if/then 单位绑定）", _mut(lambda d: d["constraints"][0].update({"unit": "ratio"})), "常量"),
        ("constraints 缺 confirmed 被拒", _mut(lambda d: d["constraints"][0].pop("confirmed")), "缺少必填字段"),
        ("额外 feature 类型被拒", _mut(lambda d: d["features"].append({"id": "F9", "type": "cone", "params": {}})), "oneOf"),
    ]
    for label, make_doc, want in schema_cases:
        doc = make_doc(example)
        errs = schema_errors(doc, schema)
        check("结构负例: " + label, any(want in e for e in errs), "; ".join(errs[:2]) or "未报错")

    # 4) 负例（语义层，结构都合法）
    def add_q(doc, **kw):
        q = {
            "id": "Q1",
            "target_kind": "parameter",
            "target_id": "corner_r",
            "question": "圆角半径是否取 R5？",
            "blocking": True,
            "status": "open",
        }
        q.update(kw)
        doc["open_questions"].append(q)

    sem_cases = [
        ("重复参数名", _mut(lambda d: d["parameters"].append(copy.deepcopy(d["parameters"][0]))), "DUPLICATE_ID", None),
        ("特征引用不存在的参数", _mut(lambda d: _feature(d, "F2")["params"].update({"diameter": {"param": "hole_x"}})), "DANGLING_REF", None),
        ("value 超出 min..max", _mut(lambda d: _set_param(d, "hole_d", value=30)), "VALUE_OUT_OF_RANGE", None),
        ("hole_d >= 基体宽（孔过大）", _mut(lambda d: _set_param(d, "hole_d", value=60, max=100)), "HOLE_TOO_LARGE", None),
        ("2*hole_inset + hole_d > min(length,width)", _mut(lambda d: _set_param(d, "hole_inset", value=30)), "HOLE_OUT_OF_BOUNDS", None),
        ("圆角半径 > min(length,width)/2", _mut(lambda d: _set_param(d, "corner_r", value=35, max=50)), "FILLET_TOO_LARGE", None),
        ("critical ai_default 未确认且缺 open_question", _mut(lambda d: _set_param(d, "corner_r", source="ai_default", confirmed=False, criticality="critical")), "MISSING_OPEN_QUESTION", False),
        ("critical ai_default 未确认但已登记 open_question → 阻断代码生成", _mut(lambda d: (_set_param(d, "corner_r", source="ai_default", confirmed=False, criticality="critical"), add_q(d))), None, True),
        ("open_question 已 resolved 但参数仍 confirmed=false", _mut(lambda d: (_set_param(d, "corner_r", source="ai_default", confirmed=False, criticality="critical"), add_q(d, status="resolved"))), "CONFIRMATION_INCONSISTENT", None),
        ("source=user 但 confirmed=false", _mut(lambda d: _set_param(d, "corner_r", confirmed=False)), "CONFIRMATION_INCONSISTENT", None),
        ("ai_default 却 confirmed=true（未转 user 口径）", _mut(lambda d: _set_param(d, "corner_r", source="ai_default", confirmed=True)), "CONFIRMATION_INCONSISTENT", None),
    ]
    for label, make_doc, want_code, want_blocked in sem_cases:
        doc = make_doc(example)
        errs = schema_errors(doc, schema)
        if errs:
            check("语义负例: " + label, False, "夹具本身结构不合法: " + errs[0])
            continue
        r = semantic_validate(doc)
        if want_code is None:
            ok = not r.errors and r.blocked_codegen == want_blocked
            detail = "; ".join(r.errors[:2]) or f"blocked={r.blocked_codegen}"
        else:
            ok = any(want_code in e for e in r.errors)
            if want_blocked is not None:
                ok = ok and r.blocked_codegen == want_blocked
            detail = "; ".join(r.errors[:2]) or "未报语义错误"
        check("语义负例: " + label, ok, detail)

    # 5) 语义负例：孔重叠（explicit_xy）+ 单位不一致（polar）
    overlap = _mut(
        lambda d: _feature(d, "F2").update(
            {
                "positions": {
                    "kind": "explicit_xy",
                    "points": [
                        {"x": {"literal": 10}, "y": {"literal": 10}},
                        {"x": {"literal": 14}, "y": {"literal": 10}},
                    ],
                }
            }
        )
    )(example)
    se = schema_errors(overlap, schema)
    r = semantic_validate(overlap) if not se else SemResult()
    check(
        "语义负例: explicit_xy 无重叠孔（中心距 4 < Ø6）",
        not se and any("HOLE_OVERLAP" in e for e in r.errors),
        "; ".join(se[:1] + r.errors[:2]) or "未报错",
    )

    unit_bad = copy.deepcopy(flange)
    _set_param(unit_bad, "start_angle", unit="mm", min=-360, max=360)
    se = schema_errors(unit_bad, schema)
    r = semantic_validate(unit_bad) if not se else SemResult()
    check(
        "语义负例: polar_array 的 start_angle_param 必须为 deg",
        not se and any("UNIT_MISMATCH" in e for e in r.errors),
        "; ".join(se[:1] + r.errors[:2]) or "未报错",
    )

    return failures


def main(argv: list[str]) -> int:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    print(f"schema: {SCHEMA_PATH}")
    print(f"结构校验实现: {'jsonschema Draft202012Validator' if HAVE_JSONSCHEMA else '内置轻量校验器（未安装 jsonschema，覆盖本 schema 用到的 2020-12 子集关键字）'}")

    if len(argv) > 1:
        doc = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        se = schema_errors(doc, schema)
        print(f"结构校验: {'PASS' if not se else 'FAIL'}")
        for e in se:
            print("  -", e)
        if se:
            return 1
        r = semantic_validate(doc)
        print(f"语义校验: {'PASS' if not r.errors else 'FAIL'}（blocked_codegen={r.blocked_codegen}）")
        for e in r.errors:
            print("  -", e)
        for w in r.warnings:
            print("  ~", w)
        return 0 if not r.errors else 1

    example = json.loads(DEFAULT_EXAMPLE.read_text(encoding="utf-8"))
    print(f"正例: {DEFAULT_EXAMPLE}")
    failures = run_selftest(schema, example)
    print(f"\n自测结果: {'全部通过' if failures == 0 else f'{failures} 项失败'}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
