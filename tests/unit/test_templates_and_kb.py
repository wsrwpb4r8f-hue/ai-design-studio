"""选项 B 第三棒：常见零件参数化模板库 + 工程规则知识库 单测。

覆盖：
  * 模板目录：10 个模板、ID 唯一、参数表（名称/类型/单位/默认值/硬边界 min-max）完整、
    默认值在硬边界内、工艺标签合法、文档可 JSON 序列化；
  * 每个模板默认参数 **真实 build123d 建模**：体积 > 0、``is_valid``、实体数符合预期、
    实测包围盒与解析公式吻合 ≤0.05 mm（另用本文件硬编码的独立期望值对账）、
    体积相对误差 ≤0.1%（硬编码独立期望值 rel=1e-5 对账）；
  * 每个模板 **坏参数负例**：硬边界越界 / 跨参数几何冲突 / 类型错误（字符串、bool、
    NaN、inf、整型参数给非整数）/ 未知参数名 → 结构化错误，不抛未捕获异常、不出任何几何
    （结果里没有 bbox/volume 字段，``build_shape`` 抛 ``TemplateError``）；
  * 每个模板默认参数可导出真实 STEP 字节（ISO-10303-21 非空）且确定性可复现；STL 字节非空；
  * 知识库：规则 ≥25 条（实际 34）、ID 唯一、必填字段完整、``source_note`` 均含非空来源
    说明与经验值免责声明、分类/严重度分布；筛选（类别/别名/严重度/关键词）准确；非法筛选报错；
  * **26 条可机检规则**逐条正例通过 + 负例准确触发（参数化覆盖全部可机检规则 id）；
    缺输入 / 非法输入 / 不适用状态、批量机检命中排序、未知指标键忽略；
  * HTTP API：``GET /api/v2/templates``、``GET /api/v2/templates/{id}``、
    ``GET /api/v2/knowledge-base/rules``（筛选）、``POST /api/v2/knowledge-base/check``
    正负例与结构化错误；既有端点不受影响；
  * 新文件/新 API 文本无本机绝对路径与密钥。
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ais.api_templates import MODULE_NAME as API_MODULE_NAME
from ais.config import load_settings
from ais.engineering.knowledge_base import (
    CATEGORIES,
    CATEGORY_LABELS,
    CHECKERS,
    KB_DISCLAIMER,
    RULES,
    SEVERITIES,
    KnowledgeBaseFilterError,
    check_metrics,
    checkable_rules,
    get_rule,
    knowledge_base_document,
    list_rules,
    normalize_category,
    rule_ids,
)
from ais.server import create_app
from ais.templates import (
    BBOX_TOLERANCE_MM,
    EXPECTED_SOLID_COUNT,
    PROCESS_TAG_LABELS,
    TEMPLATES,
    TemplateError,
    analytic_geometry,
    build_shape,
    build_template,
    default_params,
    export_step_bytes,
    export_stl_bytes,
    get_template,
    list_templates,
    template_ids,
    templates_document,
    validate_params,
)

# 本机绝对路径/密钥禁用字面量（拼接构造，避免测试文件自身命中扫描）
_FORBIDDEN_PATH_TOKENS = (
    "/work" + "space",
    "." + "scratch",
    "/Us" + "ers/",
    "C" + ":" + chr(92),
    "s" + "k-",
)

# 10 个按 brief 推荐的模板 id（必须全部实现）
EXPECTED_TEMPLATE_IDS = [
    "shaft_stepped",
    "bushing_flanged",
    "spacer_standoff",
    "u_bracket",
    "enclosure_box",
    "ribbed_gusset_plate",
    "pulley_grooved",
    "t_slot_block",
    "heatsink_fin_base",
    "bearing_housing_pillow",
]

# 默认参数下的独立期望值（由解析公式手算/独立核对，本文件硬编码，不依赖被测模块的解析实现）
EXPECTED_DEFAULT_BBOX_MM = {
    "shaft_stepped": [20.0, 20.0, 90.0],
    "bushing_flanged": [26.0, 26.0, 20.0],
    "spacer_standoff": [2.0 * 6.0 / math.sqrt(3.0), 6.0, 12.0],
    "u_bracket": [60.0, 40.0, 25.0],
    "enclosure_box": [80.0, 50.0, 32.0],
    "ribbed_gusset_plate": [100.0, 70.0, 21.0],
    "pulley_grooved": [60.0, 60.0, 20.0],
    "t_slot_block": [40.0, 30.0, 20.0],
    "heatsink_fin_base": [60.0, 40.0, 24.0],
    "bearing_housing_pillow": [120.0, 50.0, 48.0],
}

EXPECTED_DEFAULT_VOLUME_MM3 = {
    "shaft_stepped": 14912.093129,
    "bushing_flanged": 3440.043956,
    "spacer_standoff": 277.613248,
    "u_bracket": 12244.380551,
    "enclosure_box": 35748.274289,
    "ribbed_gusset_plate": 45821.415987,
    "pulley_grooved": 53445.410546,
    "t_slot_block": 18880.0,
    "heatsink_fin_base": 28800.0,
    "bearing_housing_pillow": 81969.376184,
}

# 每个模板至少一个跨参数冲突负例（参数本身均在硬边界内）
CROSS_CONSTRAINT_BAD_PARAMS = {
    "shaft_stepped": {"d1": 10.0, "d2": 20.0},
    "bushing_flanged": {"od": 12.0, "bore_d": 12.0},
    "spacer_standoff": {"af": 6.0, "hole_d": 5.5},
    "u_bracket": {"height": 8.0, "thickness": 3.0, "hole_d": 5.0},
    "enclosure_box": {"post_inset": 1.0, "post_d": 6.0, "wall": 2.5},
    "ribbed_gusset_plate": {"rib_gap": 2.0, "rib_thickness": 3.0},
    "pulley_grooved": {"width": 5.0, "groove_depth": 5.0, "groove_angle_deg": 38.0},
    "t_slot_block": {"slot_w": 8.0, "neck_w": 8.0},
    "heatsink_fin_base": {"fin_count": 30, "fin_pitch": 4.5, "fin_t": 2.0},
    "bearing_housing_pillow": {"base_t": 2.0, "embed": 2.0},
}

# 每个可机检规则的正例 / 负例指标（必须覆盖全部可机检 rule_id）
CHECKABLE_CASES: dict[str, tuple[dict, dict]] = {
    "fdm_min_wall_thickness": ({"wall_thickness_mm": 1.5}, {"wall_thickness_mm": 0.5}),
    "fdm_overhang_angle": ({"overhang_angle_deg": 30.0}, {"overhang_angle_deg": 60.0}),
    "fdm_bridge_span": ({"bridge_span_mm": 8.0}, {"bridge_span_mm": 25.0}),
    "fdm_horizontal_hole_shrinkage": ({"horizontal_hole_diameter_mm": 5.0}, {"horizontal_hole_diameter_mm": 2.0}),
    "fdm_snap_fit_clearance": ({"snap_fit_clearance_mm": 0.3}, {"snap_fit_clearance_mm": 0.05}),
    "fdm_layer_height": ({"layer_height_mm": 0.16}, {"layer_height_mm": 0.4}),
    "fdm_build_volume_fit": (
        {"bbox_x_mm": 120.0, "bbox_y_mm": 80.0, "bbox_z_mm": 40.0},
        {"bbox_x_mm": 260.0, "bbox_y_mm": 80.0, "bbox_z_mm": 40.0},
    ),
    "fdm_elephant_foot_chamfer": ({"first_layer_chamfer_mm": 0.3}, {"first_layer_chamfer_mm": 0.0}),
    "fdm_min_pin_diameter": ({"smallest_pin_diameter_mm": 2.0}, {"smallest_pin_diameter_mm": 0.6}),
    "fdm_perimeter_count": ({"perimeter_count": 3}, {"perimeter_count": 1}),
    "cnc_internal_corner_radius": (
        {"internal_corner_radius_mm": 5.0, "pocket_depth_mm": 24.0},
        {"internal_corner_radius_mm": 1.5, "pocket_depth_mm": 24.0},
    ),
    "cnc_pocket_depth_to_width_ratio": (
        {"pocket_depth_mm": 20.0, "pocket_min_width_mm": 20.0},
        {"pocket_depth_mm": 60.0, "pocket_min_width_mm": 10.0},
    ),
    "cnc_deep_hole_ld_ratio": (
        {"hole_depth_mm": 30.0, "hole_diameter_mm": 8.0},
        {"hole_depth_mm": 60.0, "hole_diameter_mm": 6.0},
    ),
    "cnc_min_wall_thickness": ({"wall_thickness_mm": 2.5}, {"wall_thickness_mm": 0.6}),
    "cnc_standard_drill_size": ({"hole_diameter_mm": 8.0}, {"hole_diameter_mm": 7.3}),
    "cnc_edge_chamfer_deburr": ({"edge_chamfer_mm": 0.3}, {"edge_chamfer_mm": 0.0}),
    "cnc_thread_engagement_depth": (
        {"thread_nominal_d_mm": 6.0, "thread_depth_mm": 10.0},
        {"thread_nominal_d_mm": 6.0, "thread_depth_mm": 6.0},
    ),
    "cnc_machine_envelope": (
        {"bbox_x_mm": 200.0, "bbox_y_mm": 150.0, "bbox_z_mm": 50.0},
        {"bbox_x_mm": 600.0, "bbox_y_mm": 100.0, "bbox_z_mm": 50.0},
    ),
    "sheet_min_bend_radius": (
        {"bend_radius_mm": 4.0, "sheet_thickness_mm": 2.0},
        {"bend_radius_mm": 1.0, "sheet_thickness_mm": 2.0},
    ),
    "sheet_hole_to_bend_distance": (
        {"hole_to_bend_distance_mm": 10.0, "sheet_thickness_mm": 2.0, "bend_radius_mm": 3.0},
        {"hole_to_bend_distance_mm": 5.0, "sheet_thickness_mm": 2.0, "bend_radius_mm": 3.0},
    ),
    "sheet_min_flange_height": (
        {"flange_height_mm": 12.0, "sheet_thickness_mm": 2.0, "bend_radius_mm": 3.0},
        {"flange_height_mm": 5.0, "sheet_thickness_mm": 2.0, "bend_radius_mm": 3.0},
    ),
    "sheet_min_hole_diameter": (
        {"hole_diameter_mm": 3.0, "sheet_thickness_mm": 2.0},
        {"hole_diameter_mm": 1.5, "sheet_thickness_mm": 2.0},
    ),
    "sheet_min_bend_width_tooling": (
        {"flange_width_mm": 10.0, "sheet_thickness_mm": 2.0},
        {"flange_width_mm": 5.0, "sheet_thickness_mm": 2.0},
    ),
    "fit_iso273_clearance_hole": (
        {"fastener_nominal_d_mm": 6.0, "clearance_hole_d_mm": 6.6},
        {"fastener_nominal_d_mm": 6.0, "clearance_hole_d_mm": 6.0},
    ),
    "fit_edge_distance_min": (
        {"hole_center_to_edge_mm": 12.0, "hole_diameter_mm": 6.0},
        {"hole_center_to_edge_mm": 6.0, "hole_diameter_mm": 6.0},
    ),
    "fit_printed_mating_clearance": (
        {"printed_clearance_per_side_mm": 0.25},
        {"printed_clearance_per_side_mm": 0.05},
    ),
}


# --------------------------------------------------------------------------- #
# 1) 模板目录元数据
# --------------------------------------------------------------------------- #
def test_catalog_has_10_templates_with_complete_metadata():
    ids = template_ids()
    assert len(ids) == len(set(ids)) == 10
    assert ids == EXPECTED_TEMPLATE_IDS
    assert [t["id"] for t in TEMPLATES] == ids
    assert len(list_templates()) == 10
    for tid in ids:
        t = get_template(tid)
        assert t is not None and t["id"] == tid
        for key in ("name", "name_en", "category", "summary", "description", "process_tags", "parameters", "constraints", "engineering_notes"):
            assert key in t and t[key], f"{tid} missing {key}"
        assert isinstance(t["parameters"], list) and len(t["parameters"]) >= 3
        assert t["process_tags"] and set(t["process_tags"]) <= set(PROCESS_TAG_LABELS)
        names = [p["name"] for p in t["parameters"]]
        assert len(names) == len(set(names)), f"{tid} duplicate parameter names"
        for p in t["parameters"]:
            assert isinstance(p["name"], str) and p["name"]
            assert isinstance(p["label"], str) and p["label"]
            assert p["unit"] in ("mm", "deg")
            assert p["type"] in ("number", "integer")
            assert isinstance(p["description"], str) and p["description"]
            assert p["min"] < p["max"]
            assert p["min"] <= p["default"] <= p["max"], f"{tid}.{p['name']} default outside bounds"
            if p["type"] == "integer":
                assert isinstance(p["default"], int)
                assert float(p["default"]).is_integer()
        assert t["constraints"] and all(c.get("id") and c.get("message") for c in t["constraints"])
        # 每个模板都声明期望实体数
        assert tid in EXPECTED_SOLID_COUNT
    assert get_template("nope") is None
    assert get_template(None) is None


def test_defaults_validate_cleanly_for_all_templates():
    for tid in template_ids():
        resolved, issues = validate_params(tid)
        assert issues == [] and resolved == default_params(tid)
        # 整数型参数解析后仍是 int
        for spec in get_template(tid)["parameters"]:
            if spec["type"] == "integer":
                assert isinstance(resolved[spec["name"]], int)


def test_templates_document_is_json_serializable_and_clean():
    doc = templates_document()
    text = json.dumps(doc, ensure_ascii=False)
    assert doc["module"] == "part_templates"
    assert doc["count"] == 10
    assert set(doc["process_tag_labels"]) == set(PROCESS_TAG_LABELS)
    assert "工程" in doc["disclaimer"]
    for forbidden in _FORBIDDEN_PATH_TOKENS:
        assert forbidden not in text
    # 返回的是深拷贝：改文档不影响目录本体
    doc["templates"][0]["name"] = "HACKED"
    assert TEMPLATES[0]["name"] != "HACKED"


# --------------------------------------------------------------------------- #
# 2) 每个模板默认参数真建模 + 包围盒/体积与解析公式核对
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tid", EXPECTED_TEMPLATE_IDS)
def test_template_default_build_measured_matches_analytic(tid):
    res = build_template(tid)
    assert res["ok"] is True, res
    assert res["template_id"] == tid
    assert res["params"] == default_params(tid)
    assert res["is_valid"] is True
    assert res["volume_mm3"] > 0.0
    assert res["solid_count"] == EXPECTED_SOLID_COUNT[tid] == res["expected_solid_count"]

    # 1) 与目录解析几何模块一致
    a = analytic_geometry(tid)
    assert a["bbox_size_mm"] == pytest.approx(EXPECTED_DEFAULT_BBOX_MM[tid], abs=1e-6)
    assert a["volume_mm3"] == pytest.approx(EXPECTED_DEFAULT_VOLUME_MM3[tid], rel=1e-5)
    assert a["solid_count"] == EXPECTED_SOLID_COUNT[tid]

    # 2) 实测包围盒 vs 解析值 ≤ 0.05 mm（硬门禁）
    measured = res["bbox_mm"]["size"]
    assert measured == pytest.approx(EXPECTED_DEFAULT_BBOX_MM[tid], abs=BBOX_TOLERANCE_MM)
    assert max(abs(m - e) for m, e in zip(measured, res["analytic_bbox_size_mm"])) <= BBOX_TOLERANCE_MM
    assert res["bbox_max_error_mm"] <= BBOX_TOLERANCE_MM
    # 3) 实测体积 vs 解析体积（硬门禁 ≤0.1%；实际接近机器精度）
    assert res["volume_mm3"] == pytest.approx(EXPECTED_DEFAULT_VOLUME_MM3[tid], rel=1e-5)
    assert res["volume_rel_error"] <= 1e-3
    # bbox min 对齐原点/对称：min.xy 为 -size/2 或 0，z 最小值为 0
    assert res["bbox_mm"]["min"][2] == pytest.approx(0.0, abs=1e-6)
    # 解析函数返回值结构
    assert set(res["bbox_mm"]) == {"min", "max", "size"}
    for vec in res["bbox_mm"].values():
        assert len(vec) == 3 and all(isinstance(float(x), float) for x in vec)


def test_partial_override_uses_defaults_and_recomputes_geometry():
    res = build_template("u_bracket", {"width": 80.0, "thickness": 4.0})
    assert res["ok"] is True, res
    assert res["params"]["width"] == 80.0 and res["params"]["thickness"] == 4.0
    assert res["params"]["depth"] == 40.0  # 未给参数回落目录默认值
    assert res["bbox_mm"]["size"] == pytest.approx([80.0, 40.0, 25.0], abs=0.05)
    # 变更后解析体积同步变化：D*(W*t + 2t(H-t)) - 4*(π/4)d²t
    expected = 40.0 * (80.0 * 4.0 + 2 * 4.0 * (25.0 - 4.0)) - math.pi * 25.0 * 4.0
    assert res["volume_mm3"] == pytest.approx(expected, rel=1e-5)
    assert res["volume_rel_error"] <= 1e-3

    # 整数型参数给整数值浮点可以接受，解析成 int
    res2 = build_template("heatsink_fin_base", {"fin_count": 6.0})
    assert res2["ok"] is True and res2["params"]["fin_count"] == 6 and isinstance(res2["params"]["fin_count"], int)
    # 改简短改：pulley 改槽角 → V 槽变宽、体积变化
    r_base = build_template("pulley_grooved")
    r_ang = build_template("pulley_grooved", {"groove_angle_deg": 50.0})
    assert r_ang["ok"] is True and r_ang["volume_mm3"] < r_base["volume_mm3"]


# --------------------------------------------------------------------------- #
# 3) 坏参数负例：结构化错误，不抛异常、不出假几何
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tid", EXPECTED_TEMPLATE_IDS)
def test_template_out_of_range_and_cross_constraint_are_structured(tid):
    # a) 硬边界越界（第一个参数取 min-1 或 max+1）
    first = get_template(tid)["parameters"][0]
    bad_val = first["min"] - 1 if first["min"] - 1 < first["max"] else first["max"] + 1
    if first["type"] == "integer":
        bad_val = int(first["min"]) - 1
    res = build_template(tid, {first["name"]: bad_val})
    assert res["ok"] is False
    assert res["error"]["code"] == "INVALID_PARAMETERS"
    codes = [i["code"] for i in res["error"]["issues"]]
    assert "PARAM_OUT_OF_RANGE" in codes
    assert "bbox_mm" not in res and "volume_mm3" not in res and "shape" not in res

    # b) 跨参数几何冲突（每个值本身都在硬边界内）
    res2 = build_template(tid, CROSS_CONSTRAINT_BAD_PARAMS[tid])
    assert res2["ok"] is False
    assert res2["error"]["code"] == "INVALID_PARAMETERS"
    codes2 = [i["code"] for i in res2["error"]["issues"]]
    assert "CROSS_PARAM_CONSTRAINT" in codes2
    for issue in res2["error"]["issues"]:
        assert issue.get("message") and issue.get("constraint_id")
    assert "bbox_mm" not in res2 and "volume_mm3" not in res2

    # c) build_shape / export 同样拒绝（抛结构化 TemplateError，不产出几何）
    with pytest.raises(TemplateError) as ei:
        build_shape(tid, CROSS_CONSTRAINT_BAD_PARAMS[tid])
    assert ei.value.code == "INVALID_PARAMETERS"
    with pytest.raises(TemplateError):
        export_step_bytes(tid, CROSS_CONSTRAINT_BAD_PARAMS[tid])


def test_invalid_value_types_unknown_params_and_unknown_template():
    # 字符串 / bool / None / NaN / inf
    for raw in ("20", True, None, float("nan"), float("inf")):
        res = build_template("shaft_stepped", {"d1": raw})
        assert res["ok"] is False, raw
        assert res["error"]["code"] == "INVALID_PARAMETERS"
        assert any(i["code"] == "INVALID_PARAMETER_TYPE" for i in res["error"]["issues"]), raw
        assert "bbox_mm" not in res
    # 整型参数给非整数 → 不四舍五入，直接报错
    res = build_template("heatsink_fin_base", {"fin_count": 8.5})
    assert res["ok"] is False and res["error"]["issues"][0]["code"] == "INVALID_PARAMETER_TYPE"
    res = build_template("heatsink_fin_base", {"fin_count": True})
    assert res["ok"] is False and res["error"]["issues"][0]["code"] == "INVALID_PARAMETER_TYPE"
    # 未知参数名
    res = build_template("u_bracket", {"nonexistent": 1.0})
    assert res["ok"] is False and res["error"]["issues"][0]["code"] == "UNKNOWN_PARAMETER"
    # 参数整体类型错误
    res = build_template("u_bracket", "not-a-dict")  # type: ignore[arg-type]
    assert res["ok"] is False and res["error"]["code"] == "INVALID_PARAMETERS"
    # 未知模板
    res = build_template("no_such_template")
    assert res["ok"] is False and res["error"]["code"] == "UNKNOWN_TEMPLATE"
    before = build_template("shaft_stepped")  # 失败调用不污染目录
    assert before["ok"] is True


def test_validation_never_clamps_or_silently_fixes_numbers():
    # 越界值不做 clamp：拒绝而不是变成边界值
    resolved, issues = validate_params("shaft_stepped", {"d1": 999.0})
    assert resolved is None and issues and issues[0]["code"] == "PARAM_OUT_OF_RANGE"
    resolved, issues = validate_params("shaft_stepped", {"d1": 20.0, "d2": 20.0})  # 相等不允许
    assert resolved is None and any(i["code"] == "CROSS_PARAM_CONSTRAINT" for i in issues)
    # 多问题一次报全（同层参数级）
    resolved, issues = validate_params("u_bracket", {"width": 5.0, "depth": -1.0, "bogus": 1.0})
    assert resolved is None
    codes = {i["code"] for i in issues}
    assert {"PARAM_OUT_OF_RANGE", "UNKNOWN_PARAMETER"} <= codes


# --------------------------------------------------------------------------- #
# 4) STEP / STL 导出
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tid", EXPECTED_TEMPLATE_IDS)
def test_template_exports_real_step_bytes(tid):
    data = export_step_bytes(tid)
    assert isinstance(data, bytes) and len(data) > 1000
    assert data.startswith(b"ISO-10303-21;")
    assert b"END-ISO-10303-21;" in data
    if tid == "enclosure_box":
        # 两实体 Compound 走 STEP 装配结构（盒体 + 盖）
        assert data.count(b"MANIFOLD_SOLID_BREP") >= 2
    else:
        # 单实体：固定时间戳 → 同参数导出字节可复现
        assert data.count(b"MANIFOLD_SOLID_BREP") == 1
        assert export_step_bytes(tid) == data


def test_template_exports_stl_bytes_and_custom_params():
    for tid in ("shaft_stepped", "enclosure_box"):
        stl = export_stl_bytes(tid)
        assert isinstance(stl, bytes) and len(stl) > 1000
        # build123d export_stl 默认二进制 STL（80 字节头 + uint32 三角面数 + 50 字节/面）
        n_tris = int.from_bytes(stl[80:84], "little")
        assert n_tris > 0 and 84 + 50 * n_tris == len(stl)
    # 自定义参数导出 STEP 也与默认不同
    default_step = export_step_bytes("u_bracket")
    wide_step = export_step_bytes("u_bracket", {"width": 70.0})
    assert wide_step != default_step and wide_step.startswith(b"ISO-10303-21;")


# --------------------------------------------------------------------------- #
# 5) 工程规则知识库
# --------------------------------------------------------------------------- #
def test_kb_rule_contract_completeness_and_distribution():
    assert len(RULES) >= 25
    ids = rule_ids()
    assert len(ids) == len(set(ids)) == len(RULES)
    checkable = checkable_rules()
    assert len(checkable) >= 10
    assert len(checkable) == sum(1 for r in RULES if r["checkable"]) == len(CHECKABLE_CASES)
    required = ("rule_id", "category", "severity", "title", "condition_summary", "recommended_range", "rationale", "source_note")
    for r in RULES:
        for key in required:
            assert isinstance(r[key], str) and r[key].strip(), f"{r.get('rule_id')} missing {key}"
        assert r["category"] in CATEGORIES and r["category"] in CATEGORY_LABELS
        assert r["severity"] in SEVERITIES
        assert "工程经验参考值" in r["source_note"]
        assert "实际" in r["source_note"]  # 明确以加工厂/标准原文为准
        assert isinstance(r["checkable"], bool)
        if r["checkable"]:
            assert r["check_id"] in CHECKERS
            assert r["metric_keys"] and all(isinstance(k, str) and k for k in r["metric_keys"])
        else:
            assert r["check_id"] is None and r["metric_keys"] == []
    # 四大类覆盖，每类 ≥5 条；三类严重度都有
    for cat in CATEGORIES:
        assert sum(1 for r in RULES if r["category"] == cat) >= 5
    assert set(r["severity"] for r in RULES) == set(SEVERITIES)
    # 可机检覆盖全部四大类且 ≥10 条
    assert set(r["category"] for r in checkable) == set(CATEGORIES)
    # get_rule 深拷贝
    one = get_rule("fdm_min_wall_thickness")
    assert one is not None and one["rule_id"] == "fdm_min_wall_thickness"
    one["title"] = "HACKED"
    assert get_rule("fdm_min_wall_thickness")["title"] != "HACKED"
    assert get_rule("nope") is None
    # 文档 JSON 序列化 + 无本机路径
    doc = knowledge_base_document()
    text = json.dumps(doc, ensure_ascii=False)
    assert doc["total_rules"] == len(RULES)
    assert doc["checkable_count"] == len(checkable)
    assert doc["count"] == len(RULES)
    assert KB_DISCLAIMER in text
    for forbidden in _FORBIDDEN_PATH_TOKENS:
        assert forbidden not in text


def test_kb_filters_by_category_alias_severity_and_keyword():
    fdm = list_rules(category="fdm")
    assert len(fdm) == 10 and all(r["category"] == "fdm_3d_print" for r in fdm)
    assert list_rules(category="fdm_3d_print") == fdm
    assert len(list_rules(category="cnc")) == 9 and all(r["category"] == "cnc_milling" for r in list_rules(category="cnc"))
    assert len(list_rules(category="sheet")) == 8 and len(list_rules(category="assembly")) == 7
    assert normalize_category("FDM") == "fdm_3d_print" and normalize_category(None) is None

    crit = list_rules(severity="critical")
    assert len(crit) >= 3 and all(r["severity"] == "critical" for r in crit)
    warn_fdm = list_rules(category="fdm", severity="warn")
    assert warn_fdm and all(r["category"] == "fdm_3d_print" and r["severity"] == "warn" for r in warn_fdm)

    hit = list_rules(q="桥接")
    assert [r["rule_id"] for r in hit] == ["fdm_bridge_span"]
    assert list_rules(category="cnc", q="桥接") == []
    assert list_rules(q="不存在的关键词xyz") == []
    # 文档筛选计数与 list_rules 一致
    doc = knowledge_base_document(category="fdm", severity="warn")
    assert doc["count"] == len(warn_fdm)
    assert doc["filters"]["category"] == "fdm_3d_print"
    assert doc["total_rules"] == len(RULES)

    for bad in ("unknown_cat", "laser"):
        with pytest.raises(KnowledgeBaseFilterError):
            list_rules(category=bad)
    with pytest.raises(KnowledgeBaseFilterError):
        list_rules(severity="fatal")
    with pytest.raises(KnowledgeBaseFilterError):
        knowledge_base_document(category="unknown_cat")


@pytest.mark.parametrize("rid", sorted(CHECKABLE_CASES))
def test_kb_each_checkable_rule_pass_and_trigger(rid):
    pos, neg = CHECKABLE_CASES[rid]
    rule = get_rule(rid)
    assert rule is not None and rule["checkable"] is True
    assert set(pos) <= set(rule["metric_keys"]) | set(rule["optional_metric_keys"])
    assert set(neg) <= set(rule["metric_keys"]) | set(rule["optional_metric_keys"])

    good = check_metrics(pos, rule_ids=[rid])
    assert good["considered_count"] == 1 and len(good["results"]) == 1
    g = good["results"][0]
    assert g["rule_id"] == rid and g["state"] == "pass" and g["triggered"] is False
    assert good["hits"] == [] and good["summary"]["pass"] == 1 and good["summary"]["triggered"] == 0
    assert g["message"] and "observed" in g and "threshold" in g
    assert g["recommended_range"] == rule["recommended_range"] and g["source_note"] == rule["source_note"]

    bad = check_metrics(neg, rule_ids=[rid])
    assert bad["considered_count"] == 1
    b = bad["results"][0]
    assert b["rule_id"] == rid and b["state"] == "triggered" and b["triggered"] is True
    assert b["severity"] == rule["severity"]
    assert [h["rule_id"] for h in bad["hits"]] == [rid]
    assert bad["summary"]["triggered"] == 1 and bad["summary"]["pass"] == 0
    assert bad["summary"]["hit_rule_ids"] == [rid]
    assert bad["summary"]["hits_by_severity"][rule["severity"]] == 1
    assert b["message"] and b["observed"]


def test_kb_check_states_missing_invalid_and_not_applicable():
    # 缺必需指标
    r = check_metrics({"wall_thickness_mm": None}, rule_ids=["fdm_min_wall_thickness"])["results"][0]
    assert r["state"] == "missing_input" and r["triggered"] is False
    r = check_metrics({"hole_to_bend_distance_mm": 5.0}, rule_ids=["sheet_hole_to_bend_distance"])["results"][0]
    assert r["state"] == "missing_input"
    # 非法输入（字符串 / bool / NaN）
    for bad in ("1.5", True, float("nan"), float("inf")):
        r = check_metrics({"wall_thickness_mm": bad}, rule_ids=["fdm_min_wall_thickness"])["results"][0]
        assert r["state"] == "invalid_input"
    # 可选指标非法 → invalid_input
    r = check_metrics(
        {"internal_corner_radius_mm": 5.0, "pocket_depth_mm": "deep"},
        rule_ids=["cnc_internal_corner_radius"],
    )["results"][0]
    assert r["state"] == "invalid_input"
    # 除以 0 的分母 → invalid_input
    r = check_metrics({"hole_depth_mm": 30.0, "hole_diameter_mm": 0.0}, rule_ids=["cnc_deep_hole_ld_ratio"])["results"][0]
    assert r["state"] == "invalid_input"
    # ISO 273 内置表外公称 → not_applicable（诚实不硬判）
    r = check_metrics(
        {"fastener_nominal_d_mm": 7.0, "clearance_hole_d_mm": 8.0},
        rule_ids=["fit_iso273_clearance_hole"],
    )["results"][0]
    assert r["state"] == "not_applicable" and r["triggered"] is False
    # 不带可选 pocket_depth 时只按 3.0 mm 下限判
    r = check_metrics({"internal_corner_radius_mm": 2.5}, rule_ids=["cnc_internal_corner_radius"])["results"][0]
    assert r["state"] == "triggered"
    r = check_metrics({"internal_corner_radius_mm": 3.0}, rule_ids=["cnc_internal_corner_radius"])["results"][0]
    assert r["state"] == "pass"

    # 过滤/空输入错误
    with pytest.raises(KnowledgeBaseFilterError):
        check_metrics({})
    with pytest.raises(KnowledgeBaseFilterError):
        check_metrics("not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(KnowledgeBaseFilterError):
        check_metrics({"wall_thickness_mm": 1.0}, rule_ids=["no_such_rule"])
    with pytest.raises(KnowledgeBaseFilterError):
        check_metrics({"wall_thickness_mm": 1.0}, categories=["nope"])
    with pytest.raises(KnowledgeBaseFilterError):
        check_metrics({"wall_thickness_mm": 1.0}, severities=["fatal"])


def test_kb_batch_check_hits_sorted_ignored_keys_and_filters():
    metrics = {
        "wall_thickness_mm": 0.6,  # FDM + CNC 两条都触发不同严重度
        "bbox_x_mm": 260.0,
        "bbox_y_mm": 80.0,
        "bbox_z_mm": 40.0,
        "overhang_angle_deg": 30.0,
        "foo_metric": 123,
    }
    rep = check_metrics(metrics, categories=["fdm"])
    assert rep["considered_count"] == 10
    assert rep["filters"]["categories"] == ["fdm"]
    assert "foo_metric" in rep["ignored_metric_keys"]
    assert rep["summary"]["hits_by_severity"]["critical"] == 1  # fdm_build_volume_fit
    assert rep["summary"]["hits_by_severity"]["warn"] == 1  # fdm_min_wall_thickness
    assert rep["summary"]["hit_rule_ids"] == ["fdm_build_volume_fit", "fdm_min_wall_thickness"]
    # critical 排在 warn 前
    assert rep["hits"][0]["severity"] == "critical" and rep["hits"][1]["severity"] == "warn"
    assert rep["summary"]["pass"] == 1  # 仅 overhang 通过；其余规则缺输入
    # 不限定类别时 CNC 的最小壁厚规则也会命中（不同严重度）
    rep_all = check_metrics(metrics)
    assert "cnc_min_wall_thickness" in rep_all["summary"]["hit_rule_ids"]
    # severities 过滤
    rep_warn = check_metrics(metrics, severities=["warn"])
    assert rep_warn["considered_count"] == 15 and all(r["severity"] == "warn" for r in rep_warn["results"])
    # 别名类别过滤
    rep_cnc = check_metrics({"wall_thickness_mm": 0.6}, categories=["cnc"])
    assert rep_cnc["considered_count"] == 8 and rep_cnc["summary"]["hit_rule_ids"] == ["cnc_min_wall_thickness"]


# --------------------------------------------------------------------------- #
# 6) HTTP API
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def api_client(tmp_path_factory):
    root = tmp_path_factory.mktemp("ais-templates-api")
    settings = load_settings(root=root, env={})
    settings.data_dir = root / "data"
    app = create_app(settings=settings)
    return TestClient(app)


def test_api_get_templates_and_template_detail(api_client):
    r = api_client.get("/api/v2/templates")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["module"] == "part_templates" and body["count"] == 10
    assert [t["id"] for t in body["templates"]] == EXPECTED_TEMPLATE_IDS
    for t in body["templates"]:
        assert t["parameters"] and t["process_tags"] and t["constraints"]

    r = api_client.get("/api/v2/templates/shaft_stepped")
    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail["ok"] is True and detail["template"]["id"] == "shaft_stepped"
    assert detail["default_params"]["d1"] == 20.0
    assert detail["expected_solid_count"] == 1
    assert detail["analytic_default"]["bbox_size_mm"] == pytest.approx([20.0, 20.0, 90.0], abs=1e-6)
    assert detail["analytic_default"]["volume_mm3"] == pytest.approx(EXPECTED_DEFAULT_VOLUME_MM3["shaft_stepped"], rel=1e-5)

    r = api_client.get("/api/v2/templates/does_not_exist")
    assert r.status_code == 404
    err = r.json()["error"]
    assert err["code"] == "UNKNOWN_TEMPLATE"


def test_api_knowledge_base_rules_filtering(api_client):
    r = api_client.get("/api/v2/knowledge-base/rules")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["module"] == "engineering_knowledge_base"
    assert body["total_rules"] == len(RULES) == body["count"] >= 25
    assert body["checkable_count"] == len(CHECKABLE_CASES) >= 10
    assert {c["id"] for c in body["categories"]} == set(CATEGORIES)

    r = api_client.get("/api/v2/knowledge-base/rules", params={"category": "fdm"})
    assert r.status_code == 200 and r.json()["count"] == 10
    r = api_client.get("/api/v2/knowledge-base/rules", params={"category": "cnc", "severity": "critical"})
    assert r.status_code == 200
    rules = r.json()["rules"]
    assert rules and all(x["category"] == "cnc_milling" and x["severity"] == "critical" for x in rules)
    r = api_client.get("/api/v2/knowledge-base/rules", params={"q": "桥接"})
    assert r.status_code == 200 and [x["rule_id"] for x in r.json()["rules"]] == ["fdm_bridge_span"]

    for params in ({"category": "bogus"}, {"severity": "fatal"}):
        r = api_client.get("/api/v2/knowledge-base/rules", params=params)
        assert r.status_code == 422
        assert r.json()["ok"] is False and r.json()["error"]["code"] == "INVALID_FILTER"


def test_api_knowledge_base_check_positive_negative_and_errors(api_client):
    # 正例：通过
    r = api_client.post(
        "/api/v2/knowledge-base/check",
        json={"metrics": {"wall_thickness_mm": 1.5}, "rule_ids": ["fdm_min_wall_thickness"]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["considered_count"] == 1
    assert body["results"][0]["state"] == "pass" and body["hits"] == []
    assert body["summary"]["triggered"] == 0

    # 负例：触发 warn
    r = api_client.post(
        "/api/v2/knowledge-base/check",
        json={"metrics": {"wall_thickness_mm": 0.6}, "rule_ids": ["fdm_min_wall_thickness"]},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["results"][0]["state"] == "triggered" and body["results"][0]["triggered"] is True
    assert [h["rule_id"] for h in body["hits"]] == ["fdm_min_wall_thickness"]
    assert body["summary"]["hits_by_severity"]["warn"] == 1

    # 类别筛选（别名）+ 多规则批量
    r = api_client.post(
        "/api/v2/knowledge-base/check",
        json={
            "metrics": {"bbox_x_mm": 260.0, "bbox_y_mm": 80.0, "bbox_z_mm": 40.0, "overhang_angle_deg": 60.0},
            "categories": ["fdm"],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["considered_count"] == 10
    assert body["summary"]["hit_rule_ids"] == ["fdm_build_volume_fit", "fdm_overhang_angle"]
    assert body["summary"]["hits_by_severity"] == {"critical": 1, "warn": 1, "info": 0}

    # 空 metrics → 422 MISSING_METRICS
    r = api_client.post("/api/v2/knowledge-base/check", json={"metrics": {}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "MISSING_METRICS"
    # 非法筛选 → 422 INVALID_FILTER
    r = api_client.post("/api/v2/knowledge-base/check", json={"metrics": {"wall_thickness_mm": 1.0}, "rule_ids": ["nope"]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_FILTER"
    r = api_client.post("/api/v2/knowledge-base/check", json={"metrics": {"wall_thickness_mm": 1.0}, "categories": ["nope"]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_FILTER"


def test_existing_endpoints_unaffected_by_new_router(api_client):
    r = api_client.get("/api/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    r = api_client.get("/api/v2/engineering/materials")
    assert r.status_code == 200 and r.json()["module"] == "engineering_materials"
    # 新模块 API 元数据标记存在
    assert API_MODULE_NAME == "templates_and_knowledge_base"


# --------------------------------------------------------------------------- #
# 7) 新文件不含本机绝对路径 / 密钥
# --------------------------------------------------------------------------- #
def test_new_files_have_no_local_paths_or_secrets():
    root = Path(__file__).resolve().parents[2]
    rel_files = [
        "ais/templates/__init__.py",
        "ais/templates/catalog.py",
        "ais/templates/builders.py",
        "ais/engineering/knowledge_base.py",
        "ais/api_templates.py",
        "tests/unit/test_templates_and_kb.py",
    ]
    # 用拼接构造禁用词，避免本测试文件自身包含这些字面量
    forbidden = _FORBIDDEN_PATH_TOKENS
    for rel in rel_files:
        p = root / rel
        assert p.is_file(), rel
        text = p.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"{rel} contains forbidden token {token!r}"
