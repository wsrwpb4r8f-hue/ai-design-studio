"""D2 提示词工程（模块 B）单测：对比保留 / 矛盾检查 / 路线推荐 / 多轮修改。

覆盖口径
--------
* ① 原始 vs 优化对比保留：original_text 一字不改、结构化优化、字段级 + 文本级 diff、
  rationale、置信度 / 完整度、版本历史链表（rev 1 → rev 2 → …）、哈希完整性与篡改检测；
* ② 需求矛盾检查：≥ 6 类矛盾（实际 12+ 类）检出、量化依据带数字、可执行建议、
  无矛盾输入 0 误报、绝不修改输入状态；
* ③ 设计路线推荐：≥ 3 条差异化路线、透明权重与加权贡献、排序随需求变化、
  诚实标明规则打分非仿真 / 非报价；
* ④ 多轮对话修改：patch 解析 → 合并 → 每轮重新矛盾检查 → 原始/上一版/新版 diff →
  破坏性或矛盾修改拦截但不覆盖当前状态 → 确认 / 取消 → 一键回退任意历史轮次；
* API（FastAPI TestClient）全部 11 条路由 + 错误信封 + 已挂 server.py 断言（统一挂载棒，`MOUNTED_IN_SERVER = True`）；
* 环境卫生：零新依赖（AST）、socket 拦截零外呼、新文件无本机路径 / 密钥、
  11 个受保护文件严格 0 字节 + ais/server.py 相对新基线 f5b1f1aa825efb1055d06d4720fcf8c85f280341
  （原基线 461d5fdb3af3164e62c3cf1762319252d3b28a4c）只增不删 ≤ +12 行（统一挂载 D 系列）、PROGRESS 顶部 D2 行（D1 行紧随其下）。
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import json
import re
import socket
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ais.api_prompt_eng import (
    MOUNTED_IN_SERVER,
    ROUTER_PREFIX,
    SessionStore,
    build_prompt_eng_router,
    create_prompt_eng_app,
)
from ais.prompt_eng import (
    COMPLETENESS_WEIGHTS,
    CRITERIA_ORDER,
    DEFAULT_TOLERANCE_BY_PROCESS,
    FIELD_LABELS,
    FIELD_ORDER,
    ROUTE_NAMES,
    RULE_IDS,
    DialogueSession,
    PromptEngError,
    RevisionChain,
    detect_contradictions,
    optimize_prompt,
    parse_instruction,
    recommend_routes,
    validate_state,
)
from ais.prompt_eng.revision import diff_states, unified_diff_text
from ais.prompt_eng.routes import ROUTE_DISCLAIMER

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMMIT = "f5b1f1aa825efb1055d06d4720fcf8c85f280341"

PROTECTED_FILES = [
    "ais/llm/prompts.py",
    "ais/checks/assertions.py",
    "docs/schema/prompt_lock.m3_v2.json",
    "docs/schema/prompt_lock.m3_v3.json",
    "docs/schema/prompt_lock.m3_v4.json",
    ".github/workflows/ci.yml",
    "docs/schema/cloud_contract.v1.schema.json",
    "docs/schema/cloud_contract.v1_1.schema.json",
    "docs/schema/cloud_contract.v1_2.schema.json",
    "pyproject.toml",
    "ais/assembly/drawing_svg.py",
]

D2_NEW_FILES = [
    "ais/prompt_eng/__init__.py",
    "ais/prompt_eng/errors.py",
    "ais/prompt_eng/schema.py",
    "ais/prompt_eng/extract.py",
    "ais/prompt_eng/revision.py",
    "ais/prompt_eng/contradictions.py",
    "ais/prompt_eng/routes.py",
    "ais/prompt_eng/dialogue.py",
    "ais/api_prompt_eng.py",
]

CLEAN_CNC_TEXT = (
    "CNC 铣削 6061 铝合金安装支架，壁厚 4 mm，公差 ±0.05 mm，承重 20 kg，批量 20 件，"
    "成本 ≤ 200 元，板厚 10 mm，孔径 6 mm，外径 40 mm，内径 20 mm，2 个安装孔"
)
CLEAN_FDM_TEXT = "FDM 打印 PETG 外壳，壁厚 2 mm，公差 ±0.3 mm，承重 5 kg，批量 20 件，成本 ≤ 80 元"
FDM_BASE_TEXT = "FDM 打印 PLA 安装支架，壁厚 2 mm，公差 ±0.3 mm，承重 5 kg，2 个安装孔，批量 10 件，成本 ≤ 80 元"


def _client() -> TestClient:
    return TestClient(create_prompt_eng_app())


def _rules(result: dict) -> list[str]:
    return [c["rule_id"] for c in result["contradictions"]]


# =========================================================================== #
# ① 原始 vs 优化提示词对比保留（Prompt Revision & Diff）
# =========================================================================== #
def test_optimize_preserves_original_exactly_and_builds_structured_optimization():
    raw = "  " + CLEAN_CNC_TEXT + "  \n"
    rev = optimize_prompt(raw)

    # 原始文本一字不改
    assert rev.original_text == raw
    assert rev.root_original_text == raw
    assert rev.revision == 1 and rev.parent_revision is None and rev.chain == (1,)

    # 结构化抽取结果
    st = rev.state
    assert st["part_name"] == "安装支架"
    assert st["process"] == "cnc_milling"
    assert st["material"] == "aluminum_6061_t6"
    assert st["wall_thickness_mm"] == 4.0
    assert st["tolerance_mm"] == 0.05
    assert st["plate_thickness_mm"] == 10.0
    assert st["hole_diameter_mm"] == 6.0
    assert st["mounting_holes"] == 2
    assert st["outer_diameter_mm"] == 40.0
    assert st["inner_diameter_mm"] == 20.0
    assert st["load_kg"] == 20.0
    assert st["batch_size"] == 20
    assert st["cost_target_cny"] == 200.0
    assert st["units"] == "mm"

    # 优化文本：保留原意 + 结构化补齐
    opt = rev.optimized_text
    assert opt.startswith("【结构化优化提示词】")
    assert opt != raw and len(opt) > len(raw)
    for token in (
        "零件：安装支架",
        "制造工艺：CNC 铣削（cnc_milling）",
        "材料：6061-T6 铝合金（aluminum_6061_t6）",
        "长度单位：mm（统一）",
        "壁厚：4 mm",
        "关键尺寸公差：±0.05 mm",
        "板厚：10 mm",
        "孔径：6 mm",
        "安装孔数量：2 个",
        "外径：Ø40 mm",
        "内径：Ø20 mm",
        "承载：20 kg",
        "目标成本：≤ 200 元",
        "批量：20 件",
    ):
        assert token in opt, f"optimized_text missing {token}"

    # 完整度 / 置信度 / 假设 / 澄清
    assert rev.completeness == 1.0
    assert 0.95 <= rev.confidence <= 1.0
    assert rev.assumptions == []
    assert rev.clarification_questions == []
    assert set(rev.completeness_detail.keys()) == set(COMPLETENESS_WEIGHTS.keys())
    assert all(v["satisfied"] for v in rev.completeness_detail.values())

    # 字段级 diff：覆盖全部状态字段，均为 extracted / normalized，before=None
    field_diff = rev.field_diff
    assert [e["field"] for e in field_diff] == [f for f in FIELD_ORDER if f in st]
    for e in field_diff:
        assert e["before"] is None
        assert e["after"] == st[e["field"]]
        assert e["change"] in ("extracted", "normalized")
        assert e["label"] == FIELD_LABELS[e["field"]]
    by_field = {e["field"]: e for e in field_diff}
    assert "CNC" in by_field["process"]["evidence"]
    assert "壁厚" in by_field["wall_thickness_mm"]["evidence"]

    # 文本级 diff：unified diff 的 "-" 行 == 原文，"+ 行"拼回优化文本
    assert "--- original" in rev.text_diff_unified and "+++ optimized" in rev.text_diff_unified
    assert ("-" + raw.rstrip("\n")) in rev.text_diff_unified
    plus_lines = [
        ln[1:]
        for ln in rev.text_diff_unified.splitlines()
        if ln.startswith("+") and not ln.startswith("+++")
    ]
    assert "\n".join(plus_lines) == opt

    # 优化理由
    assert isinstance(rev.rationale, list) and len(rev.rationale) >= 5
    assert any("识别字段「壁厚」" in s for s in rev.rationale)
    assert rev.verify_hash() is True


def test_defaults_are_marked_as_assumptions_and_never_pose_as_user_input():
    text = "FDM 打印 PLA 外壳，壁厚 2 mm"
    rev = optimize_prompt(text)
    st = rev.state
    prov = rev.provenance

    assert rev.original_text == text
    assert st["process"] == "fdm_3d_print"
    assert st["material"] == "pla"
    assert st["wall_thickness_mm"] == 2.0
    # 公差默认补齐（按 FDM 一般公差 ±0.3 mm）但必须标为 assumed_default
    assert st["tolerance_mm"] == DEFAULT_TOLERANCE_BY_PROCESS["fdm_3d_print"] == 0.3
    assert prov["tolerance_mm"]["source"] == "assumed_default"
    assert prov["tolerance_mm"]["confidence"] == 0.45
    assert prov["wall_thickness_mm"]["source"] == "user"
    assert prov["process"]["source"] == "user"
    # 无任何边界条件 → 环境假设补齐
    assert st["environment"] == "indoor_general"
    assert prov["environment"]["source"] == "assumed_default"

    assumptions = {a["field"]: a for a in rev.assumptions}
    assert set(assumptions) == {"tolerance_mm", "environment"}
    assert assumptions["tolerance_mm"]["source"] == "assumed_default"
    assert "待确认" in assumptions["tolerance_mm"]["reason"]
    assert "假设" in assumptions["tolerance_mm"]["reason"]
    assert any("未指定公差" in s for s in rev.rationale)

    # 完整度只算用户明确给出的类别：process + material + wall = 0.45
    assert rev.completeness == pytest.approx(0.45)
    assert rev.completeness_detail["tolerance"]["satisfied"] is False
    assert rev.completeness_detail["boundary_conditions"]["satisfied"] is False
    assert rev.completeness_detail["geometry"]["satisfied"] is False
    q = rev.clarification_questions
    assert len(q) == 3 and any("公差" in s for s in q) and any("几何" in s for s in q) and any("边界条件" in s for s in q)
    # 假设降低置信度
    assert 0.0 < rev.confidence < 0.9
    # 优化文本如实显示补齐值
    assert "±0.3 mm" in rev.optimized_text
    assert "室内一般环境" in rev.optimized_text


def test_material_implies_process_and_is_flagged_inferred():
    rev = optimize_prompt("做一个 PLA 小支架，壁厚 2 mm")
    assert rev.state["material"] == "pla"
    assert rev.state["process"] == "fdm_3d_print"
    assert rev.provenance["process"]["source"] == "inferred"
    assert rev.provenance["process"]["confidence"] == 0.65
    inf = [a for a in rev.assumptions if a["field"] == "process"]
    assert len(inf) == 1 and inf[0]["source"] == "inferred"
    assert "推断" in inf[0]["reason"]
    # 推断出的工艺不计入完整度（用户没明说工艺）
    assert rev.completeness_detail["process"]["satisfied"] is False
    assert rev.completeness == pytest.approx(0.30)  # material 0.15 + wall 0.15

    # 金属同理推断为 CNC
    rev2 = optimize_prompt("做一个 6061 铝合金支架，壁厚 4 mm")
    assert rev2.state["process"] == "cnc_milling"
    assert rev2.provenance["process"]["source"] == "inferred"


def test_unit_normalization_conversions_recorded_in_rationale():
    text = "CNC 铝合金支架，壁厚 0.4 cm，公差 ±10 μm，承重 500 N，耐压 6 bar，重量 1.2 kg，成本 80 元"
    rev = optimize_prompt(text)
    st = rev.state
    assert st["wall_thickness_mm"] == 4.0
    assert st["tolerance_mm"] == 0.01
    assert st["load_kg"] == pytest.approx(500 / 9.80665, rel=1e-5)
    assert st["pressure_mpa"] == 0.6
    assert st["weight_target_g"] == 1200.0
    assert st["cost_target_cny"] == 80.0

    # 原文一字不改（仍保留 0.4 cm / 10 μm / 6 bar / 1.2 kg）
    assert rev.original_text == text
    r_text = "\n".join(rev.rationale)
    assert "0.4 cm" in r_text and "4 mm" in r_text
    assert "10 μm" in r_text
    assert "500 N" in r_text and "kgf" in r_text and "9.80665" in r_text
    assert "6 bar" in r_text and "0.6 MPa" in r_text
    assert "1.2 kg" in r_text and "1200 g" in r_text
    # 换算后的字段置信度下调到 0.9
    assert rev.provenance["wall_thickness_mm"]["confidence"] == 0.9
    assert rev.provenance["tolerance_mm"]["confidence"] == 0.9
    # 换算后的值呈现在优化文本
    assert "壁厚：4 mm" in rev.optimized_text
    assert "关键尺寸公差：±0.01 mm" in rev.optimized_text
    assert rev.assumptions == []


def test_missing_units_default_to_mm_as_explicit_assumption():
    rev = optimize_prompt("CNC 铝合金支架，壁厚 4，公差 0.05")
    assert rev.state["wall_thickness_mm"] == 4.0
    assert rev.state["tolerance_mm"] == 0.05
    assert rev.provenance["units"]["source"] == "assumed_default"
    units_assumption = [a for a in rev.assumptions if a["field"] == "units"]
    assert len(units_assumption) == 1
    assert "mm" in units_assumption[0]["reason"] and "假设" in units_assumption[0]["reason"]
    assert rev.original_text == "CNC 铝合金支架，壁厚 4，公差 0.05"


def test_revision_chain_linked_history_and_original_never_overwritten():
    chain = RevisionChain(chain_id="test-chain")
    text1 = "FDM 打印 PLA 外壳，壁厚 2 mm，公差 ±0.3 mm"
    text2 = "FDM 打印 PLA 外壳，壁厚 3 mm，公差 ±0.3 mm，承重 10 kg"
    text3 = "CNC 铣削 6061 铝合金外壳，壁厚 4 mm，公差 ±0.05 mm，承重 10 kg"

    r1 = chain.add_revision(text1, note="v1")
    r1_opt_snapshot = r1.optimized_text
    r2 = chain.add_revision(text2, note="v2")
    r3 = chain.add_revision(text3, note="v3")

    assert chain.history == [1, 2, 3]
    assert (r1.revision, r1.parent_revision, r1.chain) == (1, None, (1,))
    assert (r2.revision, r2.parent_revision, r2.chain) == (2, 1, (1, 2))
    assert (r3.revision, r3.parent_revision, r3.chain) == (3, 2, (1, 2, 3))

    # 原始文本永不覆盖
    assert chain.original_text == text1
    assert r1.original_text == text1
    assert r2.original_text == text2 and r2.root_original_text == text1
    assert r3.original_text == text3 and r3.root_original_text == text1
    assert r1.optimized_text == r1_opt_snapshot  # 后续 add 不改旧节点

    # rev2 相对 rev1 的字段级 diff
    fd2 = {e["field"]: e for e in r2.field_diff}
    assert fd2["wall_thickness_mm"]["change"] == "changed"
    assert fd2["wall_thickness_mm"]["before"] == 2.0 and fd2["wall_thickness_mm"]["after"] == 3.0
    assert fd2["load_kg"]["change"] == "added" and fd2["load_kg"]["after"] == 10.0
    assert "process" not in fd2
    # rev3：工艺/材料/壁厚/公差都变了
    fd3 = {e["field"]: e for e in r3.field_diff}
    assert fd3["process"]["before"] == "fdm_3d_print" and fd3["process"]["after"] == "cnc_milling"
    assert fd3["material"]["before"] == "pla" and fd3["material"]["after"] == "aluminum_6061_t6"
    assert fd3["wall_thickness_mm"]["before"] == 3.0 and fd3["wall_thickness_mm"]["after"] == 4.0
    assert fd3["tolerance_mm"]["before"] == 0.3 and fd3["tolerance_mm"]["after"] == 0.05
    # 文本级 diff（优化文本 rev1→rev2）
    assert "壁厚：2 mm" in r2.optimized_text_diff_unified
    assert "壁厚：3 mm" in r2.optimized_text_diff_unified
    # 跨版本 diff API
    d13 = chain.diff(1, 3)
    fields13 = {e["field"]: e for e in d13["field_changes"]}
    assert fields13["wall_thickness_mm"]["before"] == 2.0 and fields13["wall_thickness_mm"]["after"] == 4.0
    assert "rev1" in d13["text_unified"] and "rev3" in d13["text_unified"]

    # 完整性自检
    integ = chain.verify_integrity()
    assert integ["ok"] is True and integ["errors"] == [] and integ["length"] == 3
    assert integ["root_original_preserved"] is True and integ["latest_revision"] == 3

    # 返回副本隔离：外部修改 to_dict()/state 不影响快照
    d = r1.to_dict()
    d["state"]["wall_thickness_mm"] = 999.0
    d["original_text"] = "hacked"
    d["rationale"].append("tampered")
    assert r1.state["wall_thickness_mm"] == 2.0
    assert r1.original_text == text1
    assert "tampered" not in r1.rationale
    st = r1.state
    st["wall_thickness_mm"] = -1
    assert r1.state["wall_thickness_mm"] == 2.0
    assert chain.get(1).original_text == text1

    with pytest.raises(PromptEngError) as ei:
        chain.get(99)
    assert ei.value.code == "REVISION_NOT_FOUND" and ei.value.http_status == 404
    with pytest.raises(PromptEngError):
        chain.get(0)


def test_revision_snapshot_tamper_is_detected_by_content_hash():
    rev = optimize_prompt(CLEAN_FDM_TEXT)
    assert rev.verify_hash() is True
    assert len(rev.content_hash) == 64 and re.fullmatch(r"[0-9a-f]{64}", rev.content_hash)

    bad = dataclasses.replace(rev, optimized_text=rev.optimized_text + "\n偷偷改一行")
    assert bad.content_hash == rev.content_hash
    assert bad.verify_hash() is False
    bad2 = dataclasses.replace(rev, original_text="被替换的原文")
    assert bad2.verify_hash() is False
    bad3 = dataclasses.replace(rev, state_json=json.dumps({"process": "cnc_milling"}))
    assert bad3.verify_hash() is False


def test_invalid_original_text_and_invalid_state_are_rejected_structured():
    for bad in ("", "   \n", None, 123, ["x"], "x" * 8001):
        with pytest.raises(PromptEngError) as ei:
            optimize_prompt(bad)  # type: ignore[arg-type]
        assert ei.value.code == "INVALID_ORIGINAL_TEXT"
        assert ei.value.http_status == 422
        assert "code" in ei.value.to_dict() and "message" in ei.value.to_dict()

    bad_states = [
        {"unknown_field": 1},
        {"wall_thickness_mm": float("nan")},
        {"wall_thickness_mm": float("inf")},
        {"wall_thickness_mm": True},
        {"wall_thickness_mm": "4"},
        {"wall_thickness_mm": 0},
        {"tolerance_mm": -0.1},
        {"process": "laser_cutter"},
        {"material": "wood"},
        {"permanent_join": "glued"},
        {"batch_size": 0},
        {"batch_size": 1.5},
        {"mounting_holes": -1},
        {"waterproof": "yes"},
        {"units": "cm"},
        {"part_name": ""},
    ]
    for st in bad_states:
        with pytest.raises(PromptEngError) as ei:
            validate_state(st)
        assert ei.value.code == "INVALID_STATE"
        assert ei.value.http_status == 422
        assert ei.value.details.get("issues")
    with pytest.raises(PromptEngError) as ei:
        validate_state(["not", "a", "dict"])  # type: ignore[arg-type]
    assert ei.value.code == "INVALID_STATE"

    # 合法的空状态与部分状态
    assert validate_state({}) == {}
    assert validate_state({"batch_size": 10.0, "load_kg": 20, "units": "mm"}) == {
        "load_kg": 20.0,
        "batch_size": 10,
        "units": "mm",
    }
    # 字段顺序稳定
    assert list(validate_state({"units": "mm", "process": "cnc_milling", "part_name": "支架"}).keys()) == [
        "part_name",
        "process",
        "units",
    ]


# =========================================================================== #
# ② 需求矛盾检查（Contradiction Detection）
# =========================================================================== #
@pytest.mark.parametrize(
    "expected_rule,expected_severity,state,expected_basis_tokens",
    [
        (
            "THIN_WALL_VS_LOAD",
            "critical",
            {"wall_thickness_mm": 0.8, "load_kg": 50, "process": "fdm_3d_print", "material": "pla"},
            ["0.8", "50", "4"],
        ),
        (
            "THIN_WALL_VS_LOAD",
            "warn",
            {"wall_thickness_mm": 1.5, "load_kg": 30, "process": "cnc_milling", "material": "aluminum_6061_t6"},
            ["1.5", "30", "2"],
        ),
        (
            "THIN_WALL_VS_PRESSURE",
            "critical",
            {"wall_thickness_mm": 1.0, "pressure_mpa": 1.6, "process": "fdm_3d_print", "material": "pla"},
            ["1 mm", "1.6", "3"],
        ),
        (
            "TIGHT_TOLERANCE_VS_PROCESS",
            "critical",
            {"tolerance_mm": 0.01, "process": "fdm_3d_print"},
            ["0.01", "0.3", "30.0"],
        ),
        (
            "TIGHT_TOLERANCE_VS_PROCESS",
            "warn",
            {"tolerance_mm": 0.1, "process": "fdm_3d_print"},
            ["0.1", "0.3"],
        ),
        (
            "WATERPROOF_NO_SEAL_GROOVE",
            "critical",
            {"waterproof": True, "seal_groove": False, "process": "cnc_milling"},
            ["seal_groove", "false"],
        ),
        (
            "WATERPROOF_OPEN_ENCLOSURE",
            "warn",
            {"waterproof": True, "seal_groove": True, "enclosure_openings": 2},
            ["2", "1"],
        ),
        (
            "SMALL_HOLE_DEEP_RATIO",
            "critical",
            {"hole_diameter_mm": 2, "plate_thickness_mm": 20, "process": "cnc_milling"},
            ["20", "2", "10.00"],
        ),
        (
            "REMOVABLE_VS_PERMANENT_JOIN",
            "critical",
            {"removable": True, "permanent_join": "welded"},
            ["焊接", "removable"],
        ),
        (
            "OUTER_DIAMETER_NOT_GREATER_THAN_INNER",
            "critical",
            {"outer_diameter_mm": 20, "inner_diameter_mm": 25},
            ["20", "25", "-2.5"],
        ),
        (
            "MATERIAL_PROCESS_MISMATCH",
            "critical",
            {"material": "aluminum_6061_t6", "process": "fdm_3d_print"},
            ["6061", "FDM"],
        ),
        (
            "COST_BELOW_PROCESS_FLOOR",
            "critical",
            {"cost_target_cny": 5, "process": "cnc_milling"},
            ["5", "30"],
        ),
        (
            "WALL_BELOW_PROCESS_MINIMUM",
            "critical",
            {"wall_thickness_mm": 0.3, "process": "fdm_3d_print"},
            ["0.3", "0.8"],
        ),
        (
            "BATCH_VS_PROCESS",
            "warn",
            {"batch_size": 200, "process": "injection_molding"},
            ["200", "300"],
        ),
        (
            "RADIAL_WALL_TOO_THIN",
            "warn",
            {"outer_diameter_mm": 10, "inner_diameter_mm": 9.5},
            ["10", "9.5", "0.25"],
        ),
        (
            "WALL_EXCEEDS_OUTER_RADIUS",
            "critical",
            {"wall_thickness_mm": 12, "outer_diameter_mm": 20},
            ["12", "20", "10"],
        ),
        (
            "CNC_TOLERANCE_BEYOND_TYPICAL",
            "warn",
            {"tolerance_mm": 0.002, "process": "cnc_milling"},
            ["0.002", "0.005"],
        ),
    ],
)
def test_contradiction_rule_detects_with_severity_basis_and_suggestions(
    expected_rule, expected_severity, state, expected_basis_tokens
):
    before = copy.deepcopy(state)
    result = detect_contradictions(state)
    matches = [c for c in result["contradictions"] if c["rule_id"] == expected_rule]
    assert matches, f"rule {expected_rule} not triggered: {[c['rule_id'] for c in result['contradictions']]}"
    hit = matches[0]
    assert hit["severity"] == expected_severity
    assert hit["title"] and hit["message"]
    assert isinstance(hit["fields"], list) and len(hit["fields"]) >= 1
    for f in hit["fields"]:
        assert f in FIELD_ORDER
    for token in expected_basis_tokens:
        assert token in hit["quantitative_basis"], f"basis missing {token!r}: {hit['quantitative_basis']}"
    assert isinstance(hit["suggestions"], list) and len(hit["suggestions"]) >= 1
    assert all(isinstance(s, str) and s.strip() for s in hit["suggestions"])
    assert hit["auto_applied"] is False
    assert all(c["auto_applied"] is False for c in result["contradictions"])
    # 绝不修改输入状态
    assert state == before


def test_detects_at_least_six_distinct_contradiction_classes():
    probes = [
        {"wall_thickness_mm": 0.8, "load_kg": 50, "process": "fdm_3d_print"},
        {"wall_thickness_mm": 1.0, "pressure_mpa": 1.6, "process": "fdm_3d_print"},
        {"tolerance_mm": 0.01, "process": "fdm_3d_print"},
        {"waterproof": True, "seal_groove": False},
        {"waterproof": True, "enclosure_openings": 2},
        {"hole_diameter_mm": 2, "plate_thickness_mm": 20, "process": "cnc_milling"},
        {"removable": True, "permanent_join": "welded"},
        {"outer_diameter_mm": 20, "inner_diameter_mm": 25},
        {"material": "aluminum_6061_t6", "process": "fdm_3d_print"},
        {"cost_target_cny": 5, "process": "cnc_milling"},
        {"wall_thickness_mm": 0.3, "process": "fdm_3d_print"},
        {"batch_size": 200, "process": "injection_molding"},
    ]
    seen: set[str] = set()
    for st in probes:
        seen.update(_rules(detect_contradictions(st)))
    # 简报点名的 6 类必须全部覆盖，实际 ≥ 12 类规则被触发
    for required in (
        "THIN_WALL_VS_LOAD",
        "THIN_WALL_VS_PRESSURE",
        "TIGHT_TOLERANCE_VS_PROCESS",
        "WATERPROOF_NO_SEAL_GROOVE",
        "WATERPROOF_OPEN_ENCLOSURE",
        "SMALL_HOLE_DEEP_RATIO",
        "REMOVABLE_VS_PERMANENT_JOIN",
        "OUTER_DIAMETER_NOT_GREATER_THAN_INNER",
    ):
        assert required in seen, f"missing contradiction class {required}"
    assert len(seen) >= 12
    assert len(RULE_IDS) == 18 and len(set(RULE_IDS)) == 18


def test_clean_inputs_produce_zero_contradictions():
    for text in (CLEAN_CNC_TEXT, CLEAN_FDM_TEXT):
        rev = optimize_prompt(text)
        res = detect_contradictions(rev.state)
        assert res["contradictions"] == [], f"false positive on clean input: {[c['rule_id'] for c in res['contradictions']]}"
        assert res["count"] == 0 and res["has_critical"] is False and res["has_warn"] is False
        assert res["checked_rules"] == list(RULE_IDS) and res["rules_checked"] == 18
        assert res["state_unchanged"] is True and res["auto_fix_applied"] is False

    # 结构化干净状态同样 0 误报
    clean_states = [
        {},
        {"process": "cnc_milling", "material": "aluminum_6061_t6", "wall_thickness_mm": 4.0, "load_kg": 20, "tolerance_mm": 0.05},
        {"process": "fdm_3d_print", "material": "petg", "wall_thickness_mm": 2.0, "tolerance_mm": 0.3, "load_kg": 5, "batch_size": 20},
        {"waterproof": True, "seal_groove": True, "enclosure_openings": 0, "process": "cnc_milling", "material": "aluminum_6061_t6", "wall_thickness_mm": 4.0},
        {"material": "pla", "process": "fdm_3d_print", "removable": False, "permanent_join": "welded", "wall_thickness_mm": 2.0},
        {"outer_diameter_mm": 40, "inner_diameter_mm": 20, "wall_thickness_mm": 4.0, "material": "aluminum_6061_t6", "process": "cnc_milling", "tolerance_mm": 0.05},
    ]
    for st in clean_states:
        res = detect_contradictions(st)
        assert res["contradictions"] == [], f"false positive on {st}: {[c['rule_id'] for c in res['contradictions']]}"


def test_contradiction_check_does_not_mutate_state_and_is_deterministic():
    state = {"tolerance_mm": 0.01, "process": "fdm_3d_print", "material": "pla", "wall_thickness_mm": 0.5}
    before = copy.deepcopy(state)
    r1 = detect_contradictions(state)
    r2 = detect_contradictions(state)
    assert state == before
    assert r1["state_unchanged"] is True and r1["auto_fix_applied"] is False
    # 绝不自动乱改用户参数：没有在 state 里插入建议值
    assert set(state.keys()) == {"tolerance_mm", "process", "material", "wall_thickness_mm"}
    assert json.dumps(r1, ensure_ascii=False, sort_keys=True) == json.dumps(r2, ensure_ascii=False, sort_keys=True)
    # 结果契约字段齐全
    for key in (
        "has_critical",
        "has_warn",
        "count",
        "critical_count",
        "warn_count",
        "contradictions",
        "checked_rules",
        "rules_checked",
        "state_unchanged",
        "auto_fix_applied",
        "disclaimer",
    ):
        assert key in r1
    assert r1["count"] == r1["critical_count"] + r1["warn_count"] == len(r1["contradictions"])
    assert "工程经验参考值" in r1["disclaimer"] and "非仿真" in r1["disclaimer"]


def test_waterproof_unspecified_seal_and_porous_fdm_warnings():
    r = detect_contradictions({"waterproof": True, "process": "fdm_3d_print"})
    rules = _rules(r)
    assert "WATERPROOF_SEAL_UNSPECIFIED" in rules
    assert "WATERPROOF_POROUS_FDM" in rules
    assert "WATERPROOF_NO_SEAL_GROOVE" not in rules
    assert all(c["severity"] == "warn" for c in r["contradictions"])

    # 密封槽存在 + 无开口 + CNC 金属 → 防水不再触发任何规则
    ok = detect_contradictions(
        {"waterproof": True, "seal_groove": True, "enclosure_openings": 0, "process": "cnc_milling", "material": "aluminum_6061_t6"}
    )
    assert ok["count"] == 0

    # 3 处及以上开口判 critical
    many = detect_contradictions({"waterproof": True, "seal_groove": True, "enclosure_openings": 3})
    hit = [c for c in many["contradictions"] if c["rule_id"] == "WATERPROOF_OPEN_ENCLOSURE"][0]
    assert hit["severity"] == "critical"


def test_micro_hole_material_mismatch_and_batch_extra_rules():
    r = detect_contradictions({"process": "fdm_3d_print", "hole_diameter_mm": 0.6})
    assert "MICRO_HOLE_BELOW_PROCESS" in _rules(r)
    r = detect_contradictions({"process": "cnc_milling", "hole_diameter_mm": 0.3})
    assert "MICRO_HOLE_BELOW_PROCESS" in _rules(r)
    r = detect_contradictions({"material": "pla", "process": "cnc_milling"})
    hit = [c for c in r["contradictions"] if c["rule_id"] == "MATERIAL_PROCESS_MISMATCH"][0]
    assert hit["severity"] == "warn"
    r = detect_contradictions({"process": "fdm_3d_print", "batch_size": 2000})
    assert "BATCH_VS_PROCESS" in _rules(r)
    r = detect_contradictions({"tolerance_mm": 0.3, "process": "sheet_metal"})
    assert "TIGHT_TOLERANCE_VS_PROCESS" not in _rules(r)


def test_contradiction_invalid_state_raises_structured_error():
    for bad in ({"nope": 1}, {"load_kg": "heavy"}, {"process": 7}, "not-a-dict"):
        with pytest.raises(PromptEngError) as ei:
            detect_contradictions(bad)  # type: ignore[arg-type]
        assert ei.value.code == "INVALID_STATE" and ei.value.http_status == 422


# =========================================================================== #
# ③ 不同设计路线推荐（Design Route Recommendation）
# =========================================================================== #
def test_route_recommendation_structure_weights_and_scores_are_transparent():
    state = {
        "process": "cnc_milling",
        "material": "aluminum_6061_t6",
        "load_kg": 100,
        "pressure_mpa": 1.2,
        "tolerance_mm": 0.01,
        "batch_size": 10,
    }
    before = copy.deepcopy(state)
    rec = recommend_routes(state)
    assert state == before

    assert rec["rule_based"] is True and rec["simulation_performed"] is False
    assert rec["fea_performed"] is False and rec["llm_used"] is False
    assert rec["recommendation_basis"] == "rule_based_heuristic_not_simulation"
    assert "不是 FEA/仿真" in rec["disclaimer"] and "不是商业报价" in rec["disclaimer"]
    assert rec["disclaimer"] == ROUTE_DISCLAIMER

    # 权重透明且和为 1
    weights = rec["weights"]
    assert list(weights.keys()) == list(CRITERIA_ORDER)
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-9)
    assert [c["id"] for c in rec["criteria"]] == list(CRITERIA_ORDER)
    for c in rec["criteria"]:
        assert c["weight"] == weights[c["id"]]
        assert c["base_weight"] == 0.2
        assert c["label"] and "基础权重" in c["rationale"]
    # 有承载/压力 → strength 被调高；有高精度 → manufacturability 被调高
    assert weights["strength"] > 0.2 and weights["manufacturability"] > 0.2

    routes = rec["routes"]
    assert rec["route_count"] == len(routes) == 4  # 批量 10 → 不含注塑路线
    assert len({r["route_id"] for r in routes}) == 4
    assert rec["ranking"] == [r["route_id"] for r in routes]
    assert rec["recommended_route_id"] == routes[0]["route_id"] == "strength_priority_cnc"
    assert rec["recommended_route_name"] == ROUTE_NAMES["strength_priority_cnc"]
    totals = [r["total_score"] for r in routes]
    assert totals == sorted(totals, reverse=True)

    for idx, r in enumerate(routes, start=1):
        assert r["rank"] == idx
        assert r["name"] == ROUTE_NAMES[r["route_id"]]
        assert r["summary"] and r["process_suggestion"] and r["material_suggestion"]
        assert set(r["scores"].keys()) == set(CRITERIA_ORDER)
        for crit, sc in r["scores"].items():
            assert 0.0 <= sc <= 10.0
        assert r["weights"] == weights
        contrib = r["weighted_contributions"]
        assert set(contrib.keys()) == set(CRITERIA_ORDER)
        for crit in CRITERIA_ORDER:
            assert contrib[crit] == pytest.approx(round(weights[crit] * r["scores"][crit], 4))
        assert r["total_score"] == pytest.approx(sum(contrib.values()), abs=1e-9)
        assert isinstance(r["pros"], list) and len(r["pros"]) >= 2
        assert isinstance(r["cons"], list) and len(r["cons"]) >= 2
        assert isinstance(r["applicable_when"], list) and len(r["applicable_when"]) >= 1
        assert isinstance(r["risks"], list) and len(r["risks"]) >= 1
        for risk in r["risks"]:
            assert risk["risk"] and risk["level"] in ("low", "medium", "high") and risk["mitigation"]
        assert r["estimated_cost_tier"] in ("low", "medium", "high")
        assert r["rule_based"] is True and r["simulation_performed"] is False and r["fea_performed"] is False

    # 路线间确实差异化：不同路线得分向量不完全相同
    vectors = {tuple(sorted(r["scores"].items())) for r in routes}
    assert len(vectors) == len(routes)


def test_route_ranking_changes_with_requirement_priorities():
    high_load = recommend_routes(
        {"process": "cnc_milling", "material": "aluminum_6061_t6", "load_kg": 100, "pressure_mpa": 1.2, "tolerance_mm": 0.01, "batch_size": 10}
    )
    low_cost_batch = recommend_routes({"cost_target_cny": 5, "batch_size": 1000})
    light = recommend_routes({"load_kg": 10, "weight_target_g": 150, "batch_size": 50})

    assert high_load["recommended_route_id"] == "strength_priority_cnc"
    assert low_cost_batch["recommended_route_id"] == "mass_production_injection"
    assert light["recommended_route_id"] == "lightweight_ribbed"

    r_high = high_load["ranking"]
    r_cost = low_cost_batch["ranking"]
    r_light = light["ranking"]
    assert r_high != r_cost and r_cost != r_light and r_high != r_light
    # 高载荷场景：强度路线明显领先轻量化路线
    by_id = {r["route_id"]: r for r in high_load["routes"]}
    assert by_id["strength_priority_cnc"]["scores"]["strength"] > by_id["lightweight_ribbed"]["scores"]["strength"]
    assert by_id["strength_priority_cnc"]["total_score"] > by_id["lightweight_ribbed"]["total_score"]
    # 低成本 + 大批量：标准件/注塑路线排在强度 CNC 前面
    assert r_cost.index("mass_production_injection") < r_cost.index("strength_priority_cnc")
    assert r_cost.index("cost_standard_parts") < r_cost.index("strength_priority_cnc")
    # 轻量化场景：轻量化路线 weight 满分且排第一
    light_by_id = {r["route_id"]: r for r in light["routes"]}
    assert light_by_id["lightweight_ribbed"]["scores"]["weight"] == 10.0
    assert r_light.index("lightweight_ribbed") < r_light.index("strength_priority_cnc")
    # 权重随特征调整：低成本场景 cost 权重最高；轻量化场景 weight 权重最高
    assert low_cost_batch["weights"]["cost"] == max(low_cost_batch["weights"].values())
    assert light["weights"]["weight"] == max(light["weights"].values())


def test_injection_route_only_appears_with_high_batch_or_injection_demand():
    low = recommend_routes({"wall_thickness_mm": 3})
    assert low["route_count"] == 4 and "mass_production_injection" not in low["ranking"]

    mid = recommend_routes({"batch_size": 300})
    assert mid["route_count"] == 5 and "mass_production_injection" in mid["ranking"]

    high = recommend_routes({"batch_size": 1000})
    inj = {r["route_id"]: r for r in high["routes"]}["mass_production_injection"]
    assert inj["scores"]["batch_fit"] == 10.0 and inj["scores"]["cost"] >= 9.0

    by_process = recommend_routes({"process": "injection_molding", "batch_size": 100})
    assert by_process["route_count"] == 5
    inj2 = {r["route_id"]: r for r in by_process["routes"]}["mass_production_injection"]
    assert inj2["scores"]["batch_fit"] == 3.0  # 批量不足 300 时注塑批量适配低


def test_route_base_weights_deterministic_and_no_mutation():
    rec = recommend_routes({})
    assert rec["weights"] == {c: 0.2 for c in CRITERIA_ORDER}
    assert rec["route_count"] == 4
    # 每条路线在无需求输入时都有完整字段且确定性
    rec2 = recommend_routes({})
    assert json.dumps(rec, ensure_ascii=False, sort_keys=True) == json.dumps(rec2, ensure_ascii=False, sort_keys=True)

    state = {"cost_target_cny": 50, "load_kg": 10, "weight_target_g": 200, "batch_size": 500}
    before = copy.deepcopy(state)
    weighted = recommend_routes(state)
    assert state == before
    w = weighted["weights"]
    assert w["cost"] > 0.2 and w["strength"] > 0.2 and w["weight"] > 0.2 and w["batch_fit"] > 0.2
    assert w["manufacturability"] < 0.2  # 无高精度/防水 → 不提升
    assert sum(w.values()) == pytest.approx(1.0, abs=1e-9)
    # 五项全提升时归一化仍为 0.2 各一份
    all_boosted = recommend_routes(
        {"cost_target_cny": 50, "load_kg": 10, "weight_target_g": 200, "tolerance_mm": 0.01, "batch_size": 500}
    )
    assert all_boosted["weights"] == {c: 0.2 for c in CRITERIA_ORDER}


def test_routes_reject_invalid_state():
    with pytest.raises(PromptEngError) as ei:
        recommend_routes({"load_kg": -5})
    assert ei.value.code == "INVALID_STATE"
    with pytest.raises(PromptEngError) as ei:
        recommend_routes({"mode": "fast"})
    assert ei.value.code == "INVALID_STATE"


# =========================================================================== #
# ④ 持续对话修改的真链路（Iterative Dialogue Revision）
# =========================================================================== #
def test_dialogue_multi_turn_patch_diff_and_rollback_points():
    session = DialogueSession(FDM_BASE_TEXT, session_id="s-multi")
    assert session.current_turn == 0
    assert session.current_state["wall_thickness_mm"] == 2.0
    assert session.current_record["revision"] == 1
    assert session.current_record["contradictions"] == []
    assert len(session.rollback_points()) == 1
    assert session.chain.original_text == FDM_BASE_TEXT

    # 第 1 轮：把壁厚改成 4 mm
    r1 = session.apply_message("把壁厚改成 4 mm")
    assert r1["status"] == "applied" and r1["applied"] is True
    assert (r1["turn"], r1["version"], r1["revision"]) == (1, 2, 2)
    assert r1["state"]["wall_thickness_mm"] == 4.0
    assert r1["patch"][0]["op"] == "set" and r1["patch"][0]["field"] == "wall_thickness_mm"
    assert r1["patch"][0]["value"] == 4.0 and r1["patch"][0]["resolved_value"] == 4.0
    prev_diff = r1["diff"]["previous_to_new"]
    assert [(d["field"], d["before"], d["after"], d["change"]) for d in prev_diff["field_changes"]] == [
        ("wall_thickness_mm", 2.0, 4.0, "changed")
    ]
    assert "壁厚：2 mm" in prev_diff["text_unified"] and "壁厚：4 mm" in prev_diff["text_unified"]
    orig_diff = r1["diff"]["original_to_new"]
    orig_wall = [d for d in orig_diff["field_changes"] if d["field"] == "wall_thickness_mm"][0]
    assert (orig_wall["before"], orig_wall["after"]) == (2.0, 4.0)
    assert "original" in orig_diff["text_unified"] and "turn1" in orig_diff["text_unified"]
    assert r1["contradictions"] == []
    assert r1["rollback_point"]["turn"] == 1 and r1["rollback_point"]["summary"]

    # 第 2 轮：改用 CNC 6061
    r2 = session.apply_message("改用 CNC 6061")
    assert r2["status"] == "applied" and r2["turn"] == 2
    assert r2["state"]["process"] == "cnc_milling" and r2["state"]["material"] == "aluminum_6061_t6"
    fields2 = {d["field"]: d for d in r2["diff"]["previous_to_new"]["field_changes"]}
    assert set(fields2) == {"process", "material"}
    assert fields2["process"]["before"] == "fdm_3d_print" and fields2["process"]["after"] == "cnc_milling"
    assert fields2["material"]["before"] == "pla" and fields2["material"]["after"] == "aluminum_6061_t6"
    # 相对原始版本累计 3 处变化：壁厚 + 工艺 + 材料
    fields2_orig = {d["field"] for d in r2["diff"]["original_to_new"]["field_changes"]}
    assert fields2_orig == {"wall_thickness_mm", "process", "material"}

    # 第 3 轮：把公差改成 ±0.05 mm
    r3 = session.apply_message("把公差改成 ±0.05 mm")
    assert r3["status"] == "applied" and r3["turn"] == 3 and r3["state"]["tolerance_mm"] == 0.05
    assert r3["contradictions"] == []
    assert [d["field"] for d in r3["diff"]["previous_to_new"]["field_changes"]] == ["tolerance_mm"]

    # 回退点记录：turn 0..3
    points = session.rollback_points()
    assert [p["turn"] for p in points] == [0, 1, 2, 3]
    assert [p["revision"] for p in points] == [1, 2, 3, 4]
    assert points[0]["label"] == "初始版本" and points[0]["kind"] == "initial"
    assert points[1]["kind"] == "modify" and "壁厚" in points[1]["label"]
    assert points[3]["status"] == "applied"
    assert all(p["summary"] for p in points)

    # 修订链与原始文本
    assert session.chain.history == [1, 2, 3, 4]
    integ = session.chain.verify_integrity()
    assert integ["ok"] is True and integ["root_original_preserved"] is True
    assert session.chain.original_text == FDM_BASE_TEXT
    assert session.chain.get(4).original_text == "把公差改成 ±0.05 mm"
    assert session.chain.get(4).parent_revision == 3
    assert session.current_state == r3["state"]


def test_dialogue_contradiction_intercepted_without_overwriting_then_confirm_and_resolve():
    text = "FDM 打印 PLA 外壳，壁厚 2 mm，公差 ±0.3 mm，承重 5 kg，批量 20 件，成本 ≤ 80 元"
    session = DialogueSession(text, session_id="s-contra")
    assert session.current_record["contradictions"] == []

    blocked = session.apply_message("把公差改成 ±0.01 mm")
    assert blocked["status"] == "needs_confirmation"
    assert blocked["applied"] is False and blocked["confirmation_required"] is True
    assert blocked["turn"] == 0 and blocked["version"] == 1
    cid = blocked["confirmation_id"]
    assert cid.startswith("conf-s-contra-")
    assert [c["rule_id"] for c in blocked["contradictions"]] == ["TIGHT_TOLERANCE_VS_PROCESS"]
    assert blocked["contradictions"][0]["severity"] == "critical"
    assert blocked["destructive"] == []
    assert any("TIGHT_TOLERANCE_VS_PROCESS" in w for w in blocked["warnings"])
    prompt = blocked["confirmation_prompt"]
    assert "未被覆盖" in prompt and "确认" in prompt and "取消" in prompt
    assert "TIGHT_TOLERANCE_VS_PROCESS" in prompt
    assert blocked["proposed_state"]["tolerance_mm"] == 0.01
    assert blocked["current_state"]["tolerance_mm"] == 0.3
    preview = blocked["diff_preview"]["previous_to_proposed"]["field_changes"]
    assert [(d["field"], d["before"], d["after"]) for d in preview] == [("tolerance_mm", 0.3, 0.01)]
    assert session.current_state["tolerance_mm"] == 0.3  # 当前有效状态未被覆盖
    assert session.current_turn == 0 and len(session.chain) == 1
    assert session.pending_confirmation is not None
    assert session.pending_confirmation["confirmation_id"] == cid

    # 回复「确认」→ 应用但矛盾保留并标记 acknowledged
    confirmed = session.apply_message("确认")
    assert confirmed["status"] == "applied_with_acknowledged_contradictions"
    assert confirmed["applied"] is True and confirmed["turn"] == 1 and confirmed["revision"] == 2
    assert confirmed["state"]["tolerance_mm"] == 0.01
    contra = confirmed["contradictions"]
    assert [(c["rule_id"], c["acknowledged"]) for c in contra] == [("TIGHT_TOLERANCE_VS_PROCESS", True)]
    assert confirmed["acknowledged_rule_ids"] == ["TIGHT_TOLERANCE_VS_PROCESS"]
    assert any("确认" in s for s in confirmed["rationale"])
    assert [d["field"] for d in confirmed["diff"]["previous_to_new"]["field_changes"]] == ["tolerance_mm"]
    assert session.pending_confirmation is None

    # 后续无关修改：已确认矛盾不再重复拦截，但仍显示（acknowledged=True）
    r2 = session.apply_message("承重改成 10 kg")
    assert r2["status"] == "applied_with_acknowledged_contradictions" and r2["turn"] == 2
    assert r2["state"]["load_kg"] == 10.0
    assert [(c["rule_id"], c["acknowledged"]) for c in r2["contradictions"]] == [("TIGHT_TOLERANCE_VS_PROCESS", True)]

    # 把公差改成 ±0.3 mm → 矛盾消失，确认记录清零
    r3 = session.apply_message("把公差改成 ±0.3 mm")
    assert r3["status"] == "applied" and r3["turn"] == 3
    assert r3["state"]["tolerance_mm"] == 0.3
    assert r3["contradictions"] == [] and r3["acknowledged_rule_ids"] == []


def test_dialogue_destructive_changes_require_confirmation_and_cancel_preserves_state():
    session = DialogueSession(FDM_BASE_TEXT, session_id="s-destr")

    r = session.apply_message("去掉两个安装孔")
    assert r["status"] == "needs_confirmation" and r["applied"] is False
    assert [d["code"] for d in r["destructive"]] == ["REMOVES_MOUNTING_HOLES"]
    assert r["destructive"][0]["field"] == "mounting_holes"
    op = r["patch"][0]
    assert (op["op"], op["field"], op["delta"], op["resolved_value"]) == ("delta", "mounting_holes", -2, 0)
    assert "破坏性" in r["confirmation_prompt"]
    assert session.current_state["mounting_holes"] == 2
    first_cid = r["confirmation_id"]

    # 取消 → 状态不变
    cancelled = session.apply_message("取消")
    assert cancelled["status"] == "cancelled" and cancelled["applied"] is False
    assert canceled_id_ok(cancelled, first_cid)
    assert session.current_state["mounting_holes"] == 2 and session.current_turn == 0
    assert session.pending_confirmation is None

    # 再次发出 → 新确认号 → 用显式 confirmation_id 确认后才应用
    r2 = session.apply_message("去掉两个安装孔")
    assert r2["status"] == "needs_confirmation"
    cid2 = r2["confirmation_id"]
    assert cid2 != first_cid
    confirmed = session.confirm(cid2)
    assert confirmed["status"] == "applied" and confirmed["applied"] is True
    assert confirmed["state"]["mounting_holes"] == 0
    assert confirmed["turn"] == 1
    assert [d["field"] for d in confirmed["diff"]["previous_to_new"]["field_changes"]] == ["mounting_holes"]
    assert confirmed["destructive"][0]["code"] == "REMOVES_MOUNTING_HOLES"

    # 删除约束字段也属破坏性：取消公差要求
    r3 = session.apply_message("取消公差要求")
    assert r3["status"] == "needs_confirmation"
    assert [d["code"] for d in r3["destructive"]] == ["REMOVES_REQUIREMENT_FIELD"]
    assert r3["destructive"][0]["field"] == "tolerance_mm"
    session.cancel()
    assert session.current_state["tolerance_mm"] == 0.3

    # 壁厚腰斩（2 → 0.8 mm）属破坏性 + 引入矛盾
    r4 = session.apply_message("把壁厚改成 0.8 mm")
    assert r4["status"] == "needs_confirmation"
    assert [d["code"] for d in r4["destructive"]] == ["DRASTIC_WALL_REDUCTION"]
    rule_ids = {c["rule_id"] for c in r4["contradictions"]}
    assert "THIN_WALL_VS_LOAD" in rule_ids and "WALL_BELOW_PROCESS_MINIMUM" in rule_ids
    assert session.current_state["wall_thickness_mm"] == 2.0


def canceled_id_ok(cancelled: dict, expected_id: str) -> bool:
    return cancelled.get("cancelled_confirmation_id") == expected_id


def test_dialogue_rollback_to_any_turn_preserves_all_history():
    session = DialogueSession(FDM_BASE_TEXT, session_id="s-roll")
    t0_state = session.current_state
    session.apply_message("把壁厚改成 4 mm")  # turn 1
    t1_state = session.current_state
    session.apply_message("把公差改成 ±0.01 mm")
    session.confirm()  # turn 2 (acknowledged contradiction)
    t2_state = session.current_state
    assert session.current_record["contradictions"][0]["acknowledged"] is True

    r = session.apply_message("回到上一版")
    assert r["status"] == "rolled_back" and r["applied"] is True
    assert r["kind"] == "rollback"
    assert (r["turn"], r["rolled_back_from_turn"], r["rollback_target_turn"]) == (3, 2, 1)
    assert r["state"] == t1_state
    assert r["state"]["tolerance_mm"] == 0.3 and r["state"]["wall_thickness_mm"] == 4.0
    assert [d["field"] for d in r["diff"]["previous_to_new"]["field_changes"]] == ["tolerance_mm"]
    assert r["contradictions"] == [] and r["acknowledged_rule_ids"] == []

    # 显式回退到初始轮次 turn 0
    r0 = session.rollback(0)
    assert r0["status"] == "rolled_back" and r0["turn"] == 4
    assert (r0["rolled_back_from_turn"], r0["rollback_target_turn"]) == (3, 0)
    assert r0["state"] == t0_state
    assert r0["state"]["wall_thickness_mm"] == 2.0 and r0["state"]["tolerance_mm"] == 0.3

    # 回退到 turn 1（壁厚 4 mm 的状态）
    r1 = session.rollback(1)
    assert r1["status"] == "rolled_back" and r1["turn"] == 5
    assert r1["state"] == t1_state

    # 历史全部保留：turns 0..5 都存在且互不销毁
    view = session.to_dict()
    turns = view["turns"]
    assert [t["turn"] for t in turns] == [0, 1, 2, 3, 4, 5]
    assert [t["kind"] for t in turns] == ["initial", "modify", "confirmed_forced", "rollback", "rollback", "rollback"]
    assert turns[2]["state"] == t2_state  # 被强制确认的旧轮次仍在
    assert turns[3]["rollback_target_turn"] == 1 and turns[4]["rollback_target_turn"] == 0
    assert view["current_turn"] == 5 and view["current_version"] == 6
    assert [p["turn"] for p in view["rollback_points"]] == [0, 1, 2, 3, 4, 5]
    assert view["rollback_points"][3]["kind"] == "rollback"

    # 修订链连续、原始文本保持
    assert session.chain.history == [1, 2, 3, 4, 5, 6]
    integ = session.chain.verify_integrity()
    assert integ["ok"] is True and integ["length"] == 6
    assert session.chain.original_text == FDM_BASE_TEXT
    assert len(view["revision_history"]) == 6

    # 非法回退
    with pytest.raises(PromptEngError) as ei:
        session.rollback(session.current_turn)
    assert ei.value.code == "ALREADY_AT_TURN" and ei.value.http_status == 409
    with pytest.raises(PromptEngError) as ei:
        session.rollback(99)
    assert ei.value.code == "TURN_NOT_FOUND" and ei.value.http_status == 404
    with pytest.raises(PromptEngError) as ei:
        session.rollback(-1)
    assert ei.value.code == "TURN_NOT_FOUND"
    with pytest.raises(PromptEngError) as ei:
        session.rollback("1")  # type: ignore[arg-type]
    assert ei.value.code == "INVALID_TARGET"


def test_dialogue_rollback_by_version_phrases():
    session = DialogueSession(FDM_BASE_TEXT, session_id="s-phrase")
    # turn 0 时「回到上一版」无上一版
    with pytest.raises(PromptEngError) as ei:
        session.apply_message("回到上一版")
    assert ei.value.code == "NO_PREVIOUS_TURN"

    session.apply_message("把壁厚改成 4 mm")  # turn 1
    session.apply_message("承重改成 12 kg")  # turn 2
    session.apply_message("成本改成 50 元")  # turn 3

    r = session.apply_message("回到第 2 版")
    assert r["status"] == "rolled_back" and r["rollback_target_turn"] == 1
    assert r["state"]["wall_thickness_mm"] == 4.0 and r["state"]["load_kg"] == 5.0

    r2 = session.apply_message("回到初始版")
    assert r2["status"] == "rolled_back" and r2["rollback_target_turn"] == 0
    assert r2["state"]["wall_thickness_mm"] == 2.0

    r3 = session.apply_message("回到第 4 版")
    assert r3["status"] == "rolled_back" and r3["rollback_target_turn"] == 3
    assert r3["state"]["load_kg"] == 12.0 and r3["state"]["cost_target_cny"] == 50.0

    # 回到当前版本 → 409
    with pytest.raises(PromptEngError) as ei:
        session.apply_message("回到第 7 版")
    assert ei.value.code == "ALREADY_AT_TURN"

    # 超出已有版本 → 404
    with pytest.raises(PromptEngError) as ei:
        session.apply_message("回到第 99 版")
    assert ei.value.code == "TURN_NOT_FOUND"

    # 版本号/轮次/次 都识别
    assert parse_instruction("回到第 3 版")["target"] == "version"
    assert parse_instruction("回到第 3 轮")["version"] == 3
    assert parse_instruction("回到第一版")["version"] == 1
    assert parse_instruction("回到初始版")["target"] == "original"
    assert parse_instruction("回到上一版")["target"] == "previous"


def test_dialogue_confirm_cancel_edge_cases_and_pending_supersedes():
    session = DialogueSession(FDM_BASE_TEXT, session_id="s-edge")
    # 无 pending 时的确认 / 取消消息
    r = session.apply_message("确认")
    assert r["status"] == "no_pending_confirmation" and r["applied"] is False
    r = session.apply_message("取消")
    assert r["status"] == "no_pending_confirmation"
    with pytest.raises(PromptEngError) as ei:
        session.confirm()
    assert ei.value.code == "NO_PENDING_CONFIRMATION" and ei.value.http_status == 409
    with pytest.raises(PromptEngError) as ei:
        session.cancel()
    assert ei.value.code == "NO_PENDING_CONFIRMATION"

    blocked = session.apply_message("把公差改成 ±0.01 mm")
    cid = blocked["confirmation_id"]

    # 确认号不匹配 → 409，pending 保留、状态不变
    with pytest.raises(PromptEngError) as ei:
        session.confirm("wrong-id")
    assert ei.value.code == "CONFIRMATION_MISMATCH"
    assert ei.value.details.get("expected") == cid
    assert session.pending_confirmation is not None and session.current_turn == 0
    with pytest.raises(PromptEngError) as ei:
        session.cancel("wrong-id")
    assert ei.value.code == "CONFIRMATION_MISMATCH"

    # 新的修改指令会取代 pending（不产生矛盾就正常应用）
    r2 = session.apply_message("承重改成 10 kg")
    assert r2["status"] == "applied" and r2["state"]["load_kg"] == 10.0
    assert session.pending_confirmation is None
    with pytest.raises(PromptEngError) as ei:
        session.confirm()
    assert ei.value.code == "NO_PENDING_CONFIRMATION"

    # 误识别为 unknown 的消息不会清掉 pending
    blocked2 = session.apply_message("把公差改成 ±0.01 mm")
    cid2 = blocked2["confirmation_id"]
    unknown = session.apply_message("今天天气不错")
    assert unknown["status"] == "not_understood"
    assert session.pending_confirmation is not None
    assert session.pending_confirmation["confirmation_id"] == cid2
    cancelled = session.cancel(cid2)
    assert cancelled["status"] == "cancelled"
    assert session.pending_confirmation is None
    assert session.current_state["tolerance_mm"] == 0.3


def test_dialogue_not_understood_no_change_and_parse_instruction():
    session = DialogueSession(FDM_BASE_TEXT, session_id="s-misc")
    r = session.apply_message("今天天气不错")
    assert r["status"] == "not_understood" and r["applied"] is False
    assert r["turn"] == 0 and len(r["supported_examples"]) >= 5
    assert r["state"] == session.current_state

    # 改成同样的值 → no_change（不生成新轮次）
    r2 = session.apply_message("把壁厚改成 2 mm")
    assert r2["status"] == "no_change" and r2["applied"] is False
    assert session.current_turn == 0 and len(session.chain) == 1

    # 空消息 / 非字符串指令
    for bad in ("", "   "):
        with pytest.raises(PromptEngError) as ei:
            session.apply_message(bad)
        assert ei.value.code == "INVALID_INSTRUCTION"
    with pytest.raises(PromptEngError) as ei:
        parse_instruction(123)  # type: ignore[arg-type]
    assert ei.value.code == "INVALID_INSTRUCTION"

    # 结构化指令解析
    p = parse_instruction("把它壁厚改成 4 mm")
    assert p["intent"] == "modify"
    assert [(o["field"], o["value"]) for o in p["operations"]] == [("wall_thickness_mm", 4.0)]
    assert parse_instruction("确认")["intent"] == "confirm"
    assert parse_instruction("取消")["intent"] == "cancel"
    p = parse_instruction("change wall thickness to 4 mm")
    assert p["intent"] == "modify" and p["operations"][0]["field"] == "wall_thickness_mm"
    assert p["operations"][0]["value"] == 4.0
    p = parse_instruction("改用 CNC 6061")
    fields = {o["field"] for o in p["operations"]}
    assert fields == {"process", "material"}
    p = parse_instruction("去掉两个安装孔")
    assert p["operations"][0] == {
        "op": "delta",
        "field": "mounting_holes",
        "delta": -2,
        "evidence": "去掉两个安装孔",
        "confidence": 0.95,
    }
    p = parse_instruction("增加 1 个安装孔")
    assert p["operations"][0]["delta"] == 1
    p = parse_instruction("取消公差要求")
    assert p["operations"][0]["op"] == "remove" and p["operations"][0]["field"] == "tolerance_mm"


def test_dialogue_material_change_conflict_and_english_wall_edit():
    session = DialogueSession(FDM_BASE_TEXT, session_id="s-eng")
    r = session.apply_message("改用 CNC 6061")
    assert r["status"] == "applied"
    assert r["state"]["process"] == "cnc_milling" and r["state"]["material"] == "aluminum_6061_t6"

    # CNC 7075? 用 PETG + CNC → 材料-工艺不匹配 warn → 拦截
    blocked = session.apply_message("改用 PETG")
    assert blocked["status"] == "needs_confirmation"
    assert [c["rule_id"] for c in blocked["contradictions"]] == ["MATERIAL_PROCESS_MISMATCH"]
    assert blocked["contradictions"][0]["severity"] == "warn"
    assert blocked["proposed_state"]["material"] == "petg"
    assert session.current_state["material"] == "aluminum_6061_t6"
    session.cancel()
    assert session.current_state["material"] == "aluminum_6061_t6"

    # 同时说工艺 + 材料 → 无矛盾直接应用
    r2 = session.apply_message("改用 FDM 打印 PETG")
    assert r2["status"] == "applied"
    assert r2["state"]["process"] == "fdm_3d_print" and r2["state"]["material"] == "petg"

    # 英文修改指令
    r3 = session.apply_message("change wall thickness to 5 mm")
    assert r3["status"] == "applied" and r3["state"]["wall_thickness_mm"] == 5.0


# =========================================================================== #
# API（FastAPI TestClient，独立 app；不挂 server.py）
# =========================================================================== #
def test_api_status_and_optimize_endpoints():
    client = _client()

    st = client.get("/api/v2/prompt-eng/status")
    assert st.status_code == 200
    body = st.json()
    assert body["ok"] is True and body["module"] == "prompt_engineering"
    assert body["mounted_in_server"] is True
    assert body["router_prefix"] == "/api/v2/prompt-eng"
    assert body["engine"] == "deterministic_rule_based"
    assert body["llm_connected"] is False and body["external_calls"] is False
    assert body["simulation_performed"] is False and body["fea_performed"] is False
    assert body["new_dependencies"] == 0
    assert body["contradiction_rules"] == list(RULE_IDS)
    assert body["contradiction_rule_count"] == len(RULE_IDS) == 18
    assert body["features"] == [
        "prompt_revision_and_diff",
        "contradiction_detection",
        "design_route_recommendation",
        "iterative_dialogue_revision",
    ]
    assert set(body["route_templates"].keys()) == set(ROUTE_NAMES.keys())
    assert body["default_tolerance_by_process"] == DEFAULT_TOLERANCE_BY_PROCESS
    assert body["state_fields"] == list(FIELD_ORDER)
    assert "非仿真" in body["disclaimer"]

    r = client.post("/api/v2/prompt-eng/optimize", json={"original_text": CLEAN_CNC_TEXT, "note": "api-opt"})
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["module"] == "prompt_engineering"
    rev = j["revision"]
    assert rev["original_text"] == CLEAN_CNC_TEXT
    assert rev["revision"] == 1 and rev["note"] == "api-opt"
    assert rev["state"]["process"] == "cnc_milling" and rev["completeness"] == 1.0
    assert rev["optimized_text"].startswith("【结构化优化提示词】")
    assert rev["text_diff_unified"] and rev["field_diff"]
    assert j["contradictions"] == [] and j["contradiction_count"] == 0 and j["has_critical"] is False

    r2 = client.post(
        "/api/v2/prompt-eng/optimize",
        json={"original_text": "FDM 打印 PLA 外壳，壁厚 1 mm，公差 ±0.01 mm"},
    )
    assert r2.status_code == 200
    j2 = r2.json()
    assert j2["has_critical"] is True and j2["has_warn"] is True
    rules = [c["rule_id"] for c in j2["contradictions"]]
    assert "TIGHT_TOLERANCE_VS_PROCESS" in rules and "WALL_BELOW_PROCESS_MINIMUM" in rules

    # 错误信封
    bad = client.post("/api/v2/prompt-eng/optimize", json={})
    assert bad.status_code == 422 and bad.json()["ok"] is False
    assert bad.json()["error"]["code"] == "INVALID_ORIGINAL_TEXT"
    bad = client.post("/api/v2/prompt-eng/optimize", json={"original_text": 123})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "INVALID_ORIGINAL_TEXT"
    bad = client.post("/api/v2/prompt-eng/optimize", json={"original_text": CLEAN_FDM_TEXT, "note": 5})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "INVALID_BODY"
    bad = client.post("/api/v2/prompt-eng/optimize", content=b"not json", headers={"content-type": "application/json"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "INVALID_BODY"
    bad = client.post("/api/v2/prompt-eng/optimize", content=b"[]", headers={"content-type": "application/json"})
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "INVALID_BODY"


def test_api_contradictions_and_routes_endpoints():
    client = _client()

    r = client.post("/api/v2/prompt-eng/contradictions", json={"state": {"outer_diameter_mm": 20, "inner_diameter_mm": 25}})
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True
    assert [c["rule_id"] for c in j["contradictions"]] == ["OUTER_DIAMETER_NOT_GREATER_THAN_INNER"]
    assert j["count"] == 1 and j["has_critical"] is True and j["has_warn"] is False
    assert j["checked_rules"] == list(RULE_IDS) and j["rules_checked"] == 18
    assert j["state_unchanged"] is True and j["auto_fix_applied"] is False
    assert "derived_state" not in j

    r = client.post("/api/v2/prompt-eng/contradictions", json={"text": "外径 20 mm，内径 25 mm"})
    assert r.status_code == 200
    j = r.json()
    assert j["derived_state"]["outer_diameter_mm"] == 20.0 and j["derived_state"]["inner_diameter_mm"] == 25.0
    assert [c["rule_id"] for c in j["contradictions"]] == ["OUTER_DIAMETER_NOT_GREATER_THAN_INNER"]

    # 干净输入 0 条
    r = client.post("/api/v2/prompt-eng/contradictions", json={"text": CLEAN_CNC_TEXT})
    assert r.status_code == 200 and r.json()["contradictions"] == [] and r.json()["count"] == 0

    # 非法输入
    r = client.post("/api/v2/prompt-eng/contradictions", json={"state": {"nope": 1}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_STATE"
    r = client.post("/api/v2/prompt-eng/contradictions", json={"state": {"process": "laser"}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_STATE"
    r = client.post("/api/v2/prompt-eng/contradictions", json={})
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_BODY"
    r = client.post("/api/v2/prompt-eng/contradictions", json={"state": {}, "text": "x"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_BODY"
    r = client.post("/api/v2/prompt-eng/contradictions", json={"text": "   "})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_STATE"

    # routes（state）
    r = client.post(
        "/api/v2/prompt-eng/routes",
        json={"state": {"load_kg": 100, "tolerance_mm": 0.01, "batch_size": 10}},
    )
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["rule_based"] is True and j["simulation_performed"] is False
    assert j["recommended_route_id"] == "strength_priority_cnc"
    assert j["route_count"] == len(j["routes"]) == 4
    assert j["ranking"][0] == "strength_priority_cnc"
    assert sum(j["weights"].values()) == pytest.approx(1.0, abs=1e-9)
    assert "derived_state" not in j

    # routes（text）
    r = client.post("/api/v2/prompt-eng/routes", json={"text": CLEAN_CNC_TEXT})
    assert r.status_code == 200
    j = r.json()
    assert j["derived_state"]["material"] == "aluminum_6061_t6"
    assert j["recommended_route_id"] in ROUTE_NAMES and j["route_count"] >= 4
    assert all(x["simulation_performed"] is False and x["rule_based"] is True for x in j["routes"])

    r = client.post("/api/v2/prompt-eng/routes", json={"state": {"load_kg": -5}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_STATE"
    r = client.post("/api/v2/prompt-eng/routes", json={})
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_BODY"


def test_api_session_full_dialogue_confirm_cancel_rollback_flow():
    client = _client()
    base = "/api/v2/prompt-eng/sessions"

    r = client.post(base, json={"session_id": "api-sess-1", "initial_text": FDM_BASE_TEXT})
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["session"]["session_id"] == "api-sess-1"
    sess = j["session"]
    assert sess["current_turn"] == 0 and sess["current_version"] == 1
    assert sess["state"]["wall_thickness_mm"] == 2.0
    assert len(sess["revision_history"]) == 1 and len(sess["rollback_points"]) == 1
    assert sess["revision_integrity"]["ok"] is True

    # 重复 / 非法会话 ID / 缺初始文本
    r = client.post(base, json={"session_id": "api-sess-1", "initial_text": FDM_BASE_TEXT})
    assert r.status_code == 409 and r.json()["error"]["code"] == "SESSION_EXISTS"
    r = client.post(base, json={"session_id": "!!bad!!", "initial_text": FDM_BASE_TEXT})
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_SESSION_ID"
    r = client.post(base, json={"session_id": "ok-id-2"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_ORIGINAL_TEXT"

    # GET session
    r = client.get(f"{base}/api-sess-1")
    assert r.status_code == 200 and r.json()["session"]["current_turn"] == 0

    # 第 1 轮：壁厚 2 → 4 mm
    r = client.post(f"{base}/api-sess-1/messages", json={"text": "把壁厚改成 4 mm"})
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["status"] == "applied" and j["turn"] == 1 and j["version"] == 2
    assert j["state"]["wall_thickness_mm"] == 4.0
    fd = j["diff"]["previous_to_new"]["field_changes"]
    assert [(d["field"], d["before"], d["after"]) for d in fd] == [("wall_thickness_mm", 2.0, 4.0)]
    assert j["diff"]["original_to_new"]["text_unified"]
    assert j["rollback_point"]["turn"] == 1

    # 第 2 轮（被拦截）：公差 ±0.01 mm 与 FDM 矛盾
    r = client.post(f"{base}/api-sess-1/messages", json={"text": "把公差改成 ±0.01 mm"})
    assert r.status_code == 200
    j = r.json()
    assert j["status"] == "needs_confirmation" and j["applied"] is False and j["confirmation_required"] is True
    cid = j["confirmation_id"]
    assert [c["rule_id"] for c in j["contradictions"]] == ["TIGHT_TOLERANCE_VS_PROCESS"]
    assert j["proposed_state"]["tolerance_mm"] == 0.01 and j["current_state"]["tolerance_mm"] == 0.3

    # 未确认前 GET 仍显示旧状态，待确认可见
    r = client.get(f"{base}/api-sess-1")
    assert r.json()["session"]["current_turn"] == 1
    assert r.json()["session"]["state"]["tolerance_mm"] == 0.3
    assert r.json()["session"]["pending_confirmation"]["confirmation_id"] == cid

    # 确认 → 第 2 轮（turn 2）应用；矛盾标记 acknowledged
    r = client.post(f"{base}/api-sess-1/confirm", json={"confirmation_id": cid})
    assert r.status_code == 200
    j = r.json()
    assert j["status"] == "applied_with_acknowledged_contradictions" and j["turn"] == 2
    assert j["state"]["tolerance_mm"] == 0.01
    assert [(c["rule_id"], c["acknowledged"]) for c in j["contradictions"]] == [("TIGHT_TOLERANCE_VS_PROCESS", True)]

    # 第 3 轮（被拦截 · 破坏性）：去掉两个安装孔
    r = client.post(f"{base}/api-sess-1/messages", json={"text": "去掉两个安装孔"})
    assert r.status_code == 200
    j = r.json()
    assert j["status"] == "needs_confirmation"
    assert [d["code"] for d in j["destructive"]] == ["REMOVES_MOUNTING_HOLES"]
    assert j["current_state"]["mounting_holes"] == 2

    # 取消
    r = client.post(f"{base}/api-sess-1/cancel", json={})
    assert r.status_code == 200
    j = r.json()
    assert j["status"] == "cancelled" and j["applied"] is False
    assert j["state"]["mounting_holes"] == 2

    # 自然语言回到上一版 → 回退到 turn 1
    r = client.post(f"{base}/api-sess-1/messages", json={"text": "回到上一版"})
    assert r.status_code == 200
    j = r.json()
    assert j["status"] == "rolled_back" and j["turn"] == 3
    assert j["rollback_target_turn"] == 1
    assert j["state"]["wall_thickness_mm"] == 4.0 and j["state"]["tolerance_mm"] == 0.3

    # 显式 rollback 到 turn 0
    r = client.post(f"{base}/api-sess-1/rollback", json={"target_turn": 0})
    assert r.status_code == 200
    j = r.json()
    assert j["status"] == "rolled_back" and j["turn"] == 4
    assert j["state"]["wall_thickness_mm"] == 2.0 and j["state"]["tolerance_mm"] == 0.3

    # 回退点列表
    r = client.get(f"{base}/api-sess-1/rollback-points")
    assert r.status_code == 200
    j = r.json()
    assert j["current_turn"] == 4 and j["current_version"] == 5
    assert [p["turn"] for p in j["rollback_points"]] == [0, 1, 2, 3, 4]
    assert [p["kind"] for p in j["rollback_points"]] == ["initial", "modify", "confirmed_forced", "rollback", "rollback"]

    # 会话整体视图
    r = client.get(f"{base}/api-sess-1")
    sess = r.json()["session"]
    assert len(sess["turns"]) == 5
    assert len(sess["revision_history"]) == 5
    assert sess["revision_integrity"]["ok"] is True
    assert sess["revision_history"][0]["original_text"] == FDM_BASE_TEXT
    assert sess["revision_history"][-1]["root_original_text"] == FDM_BASE_TEXT
    assert sess["pending_confirmation"] is None


def test_api_error_statuses_and_envelopes():
    client = _client()
    base = "/api/v2/prompt-eng/sessions"

    r = client.get(f"{base}/does-not-exist")
    assert r.status_code == 404
    j = r.json()
    assert j["ok"] is False and j["module"] == "prompt_engineering"
    assert j["error"]["code"] == "SESSION_NOT_FOUND" and j["error"]["message"]

    r = client.post(f"{base}/does-not-exist/messages", json={"text": "把壁厚改成 4 mm"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "SESSION_NOT_FOUND"
    r = client.post(f"{base}/does-not-exist/confirm", json={})
    assert r.status_code == 404 and r.json()["error"]["code"] == "SESSION_NOT_FOUND"

    r = client.post(base, json={"session_id": "err-sess", "initial_text": FDM_BASE_TEXT})
    assert r.status_code == 200

    # 无待确认时确认 / 取消 → 409
    r = client.post(f"{base}/err-sess/confirm", json={})
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_PENDING_CONFIRMATION"
    r = client.post(f"{base}/err-sess/cancel", json={})
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_PENDING_CONFIRMATION"

    # 产生待确认后：确认号类型错误 / 不匹配
    r = client.post(f"{base}/err-sess/messages", json={"text": "把公差改成 ±0.01 mm"})
    cid = r.json()["confirmation_id"]
    r = client.post(f"{base}/err-sess/confirm", json={"confirmation_id": 123})
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_BODY"
    r = client.post(f"{base}/err-sess/confirm", json={"confirmation_id": "nope"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "CONFIRMATION_MISMATCH"
    assert r.json()["error"]["expected"] == cid
    r = client.post(f"{base}/err-sess/cancel", json={"confirmation_id": "nope"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "CONFIRMATION_MISMATCH"
    # 取消成功后无 pending
    assert client.post(f"{base}/err-sess/cancel", json={"confirmation_id": cid}).status_code == 200
    assert client.post(f"{base}/err-sess/confirm", json={}).status_code == 409

    # 消息缺少 text
    r = client.post(f"{base}/err-sess/messages", json={})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_INSTRUCTION"
    r = client.post(f"{base}/err-sess/messages", json={"text": "  "})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_INSTRUCTION"

    # rollback 参数校验
    r = client.post(f"{base}/err-sess/rollback", json={})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_TARGET"
    r = client.post(f"{base}/err-sess/rollback", json={"target_turn": "0"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_TARGET"
    r = client.post(f"{base}/err-sess/rollback", json={"target_turn": True})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_TARGET"
    r = client.post(f"{base}/err-sess/rollback", json={"target_turn": 99})
    assert r.status_code == 404 and r.json()["error"]["code"] == "TURN_NOT_FOUND"
    r = client.post(f"{base}/err-sess/rollback", json={"target_turn": 0})
    assert r.status_code == 409 and r.json()["error"]["code"] == "ALREADY_AT_TURN"

    # 方法不允许
    assert client.get("/api/v2/prompt-eng/optimize").status_code == 405
    # 错误信封统一
    for resp in (client.get(f"{base}/x"), client.post("/api/v2/prompt-eng/optimize", json={})):
        b = resp.json()
        assert b["ok"] is False and b["module"] == "prompt_engineering"
        assert set(b["error"].keys()) >= {"code", "message"}


def test_api_mounted_and_route_inventory():
    assert MOUNTED_IN_SERVER is True
    assert ROUTER_PREFIX == "/api/v2/prompt-eng"

    server_src = (REPO_ROOT / "ais" / "server.py").read_text(encoding="utf-8")
    assert "from ais.api_prompt_eng import build_prompt_eng_router" in server_src
    assert server_src.count("app.include_router(build_prompt_eng_router())") == 1

    router = build_prompt_eng_router()
    assert router.prefix == ROUTER_PREFIX
    actual = set()
    for route in router.routes:
        for method in route.methods:
            if method in ("HEAD", "OPTIONS"):
                continue
            actual.add((method, route.path))
    expected = {
        ("GET", "/api/v2/prompt-eng/status"),
        ("POST", "/api/v2/prompt-eng/optimize"),
        ("POST", "/api/v2/prompt-eng/contradictions"),
        ("POST", "/api/v2/prompt-eng/routes"),
        ("POST", "/api/v2/prompt-eng/sessions"),
        ("GET", "/api/v2/prompt-eng/sessions/{session_id}"),
        ("POST", "/api/v2/prompt-eng/sessions/{session_id}/messages"),
        ("POST", "/api/v2/prompt-eng/sessions/{session_id}/confirm"),
        ("POST", "/api/v2/prompt-eng/sessions/{session_id}/cancel"),
        ("POST", "/api/v2/prompt-eng/sessions/{session_id}/rollback"),
        ("GET", "/api/v2/prompt-eng/sessions/{session_id}/rollback-points"),
    }
    assert actual == expected and len(actual) == 11

    # 独立 app 之间会话仓库隔离
    app1 = create_prompt_eng_app()
    app2 = create_prompt_eng_app()
    c1, c2 = TestClient(app1), TestClient(app2)
    assert c1.post("/api/v2/prompt-eng/sessions", json={"session_id": "iso", "initial_text": FDM_BASE_TEXT}).status_code == 200
    assert c2.get("/api/v2/prompt-eng/sessions/iso").status_code == 404
    # 显式注入 SessionStore
    store = SessionStore()
    app3 = create_prompt_eng_app(store=store)
    c3 = TestClient(app3)
    c3.post("/api/v2/prompt-eng/sessions", json={"session_id": "inj", "initial_text": FDM_BASE_TEXT})
    assert len(store) == 1


# =========================================================================== #
# 环境卫生与守卫
# =========================================================================== #
def test_zero_new_dependencies_and_offline_socket_blocked(monkeypatch):
    allowed_top = {
        "__future__",
        "copy",
        "dataclasses",
        "difflib",
        "hashlib",
        "json",
        "math",
        "re",
        "threading",
        "typing",
        "unicodedata",
        "uuid",
        "fastapi",
        "ais",
    }
    forbidden = {
        "requests",
        "httpx",
        "urllib",
        "http",
        "socket",
        "sqlite3",
        "subprocess",
        "shutil",
        "tempfile",
        "torch",
        "numpy",
        "trimesh",
        "build123d",
        "yaml",
        "pickle",
        "openai",
        "anthropic",
        "aiohttp",
        "numpy",
    }
    for rel in D2_NEW_FILES:
        path = REPO_ROOT / rel
        assert path.exists(), f"missing new file {rel}"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                assert name not in forbidden, f"{rel} imports forbidden dependency {name}"
                assert name in allowed_top, f"{rel} imports unexpected top-level module {name}"

    # 拦截 socket 后完整引擎流程仍可运行（零外呼）
    real_socket = socket.socket

    class _BlockedSocket(real_socket):
        def __init__(self, *args, **kwargs):
            raise AssertionError("network access attempted during D2 prompt_eng operations")

    monkeypatch.setattr(socket, "socket", _BlockedSocket)
    try:
        rev = optimize_prompt(FDM_BASE_TEXT)
        check = detect_contradictions(rev.state)
        assert check["count"] == 0
        rec = recommend_routes(rev.state)
        assert rec["route_count"] >= 4 and rec["rule_based"] is True
        session = DialogueSession(FDM_BASE_TEXT, session_id="offline")
        assert session.apply_message("把壁厚改成 4 mm")["status"] == "applied"
        blocked = session.apply_message("把公差改成 ±0.01 mm")
        assert blocked["status"] == "needs_confirmation"
        assert session.confirm()["status"] == "applied_with_acknowledged_contradictions"
        rb = session.apply_message("回到初始版")
        assert rb["status"] == "rolled_back" and rb["state"]["wall_thickness_mm"] == 2.0
        assert session.chain.verify_integrity()["ok"] is True
    finally:
        monkeypatch.undo()
    assert socket.socket is real_socket


def test_new_files_have_no_local_paths_or_secrets():
    files = [REPO_ROOT / rel for rel in D2_NEW_FILES] + [REPO_ROOT / "tests" / "unit" / "test_d2_prompt_engineering.py"]
    # 用拼接避免测试文件自身命中这些字面量
    forbidden_literals = [
        "/work" + "space",
        "/ho" + "me/",
        "/Us" + "ers/",
        ".scra" + "tch",
        "C:\\\\Us" + "ers",
        "/ro" + "ot/",
        "/tm" + "p/",
        "D:" + chr(92) * 2,
        "file:" + "//",
    ]
    secret_re = re.compile(
        r"(sk-[A-Za-z0-9]{12,}|Bearer\s+[A-Za-z0-9._-]{12,}|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,})"
    )
    for path in files:
        text = path.read_text(encoding="utf-8")
        for bad in forbidden_literals:
            assert bad not in text, f"{path.name} contains forbidden local path marker {bad!r}"
        assert not secret_re.search(text), f"{path.name} contains a secret-like token"

    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8")
    d2_lines = [ln for ln in progress.splitlines() if "D2" in ln and "feat/d2-prompt-engineering" in ln]
    assert d2_lines, "docs/PROGRESS.md missing D2 line"
    for line in d2_lines:
        for bad in forbidden_literals:
            assert bad not in line, f"PROGRESS D2 line contains forbidden marker {bad!r}"
        assert not secret_re.search(line)


def test_protected_files_and_server_py_zero_byte_diff():
    try:
        which = subprocess.run(
            ["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20
        )
    except Exception:  # pragma: no cover
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")

    assert len(PROTECTED_FILES) == 11
    # 11 个受保护文件相对新基线 f5b1f1a（原基线 461d5fd）必须严格 0 字节
    diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", *PROTECTED_FILES],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"D2 must leave 11 protected files byte-identical: {diff.stdout}"

    # 11 个受保护文件 + api_projects.py / api_connector.py 在本棒严格 0 字节；
    # ais/server.py 为统一挂载 D 系列棒单列「只增不删、最多 +12 行」（D2/D3/D4/D7 各 3 行）
    untouched = ["ais/api_projects.py", "ais/api_connector.py"]
    diff2 = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", *untouched],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert diff2.returncode == 0, diff2.stderr
    assert diff2.stdout.strip() == "", f"D2 must not touch api_projects.py/api_connector.py: {diff2.stdout}"
    server_diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", "ais/server.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert server_diff.returncode == 0, server_diff.stderr
    if server_diff.stdout.strip():
        added_s, deleted_s, _rest = server_diff.stdout.strip().split("\t", 2)
        assert int(deleted_s) == 0, f"ais/server.py deleted lines vs base: {server_diff.stdout}"
        assert int(added_s) <= 12, f"ais/server.py added more than the allowed 12 mount lines (D2~D7): {server_diff.stdout}"

    status = subprocess.run(
        ["git", "status", "--porcelain", "--", *PROTECTED_FILES, *untouched],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert status.returncode == 0 and status.stdout.strip() == "", status.stdout


def test_progress_documentation_line_is_honest_and_on_top():
    lines = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    d2_index = next((i for i, ln in enumerate(lines) if "D2" in ln and "feat/d2-prompt-engineering" in ln), -1)
    assert d2_index >= 0, "docs/PROGRESS.md missing D2 line"
    c7_index = next(
        (i for i, ln in enumerate(lines) if "C7" in ln and "feat/c7-connector-and-cloud-pipeline" in ln), -1
    )
    assert c7_index >= 0 and d2_index < c7_index, "D2 line must sit at the top of the status list"
    assert lines[d2_index + 1].startswith("- **D1"), "D1 line must immediately follow the D2 line"
    line = lines[d2_index]
    assert line.startswith("- **D2")
    for token in (
        "ais/prompt_eng/",
        "ais/api_prompt_eng.py",
        "tests/unit/test_d2_prompt_engineering.py",
        "feat/d2-prompt-engineering",
        "MOUNTED_IN_SERVER = False",
        "f5b1f1a",
        "461d5fd",
        "2,018",
        "2,071",
        "18 条",
    ):
        assert token in line, f"PROGRESS D2 line missing token: {token}"
    assert line.rstrip().endswith("| 后台任务（执行小唐12 的 brief） |")
    assert "/work" + "space" not in line and ".scra" + "tch" not in line
