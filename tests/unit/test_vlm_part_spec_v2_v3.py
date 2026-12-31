"""Regression tests for vlm-part-spec-v2-v3 + GEMINI_RESPONSE_SCHEMA + two small fixes.

Covers (Pachat #382/#384 approved scope, all inline fixtures, zero external files):

  1. ``pub-dwg-01``-like high-confidence spec with no-reason S15 human-confirmation
     ``open_questions`` -> ``needs_confirmation`` (NOT ``safe_gate_blocked``), passes
     v2 contract validation, never enters build, parameters stay ``confirmed=false``.
  2. ``pub-dwg-03``-like high-confidence spec with no-reason S15 questions +
     ``polar_array`` top-level ``positions`` + ``start_angle`` (``min=-360, value=0,
     max=360, unit="deg"``) -> ``needs_confirmation`` with 0 schema errors.
  3. ``safe-gate-01-blurry``-like refusal (``parameters=[]``, ``features=[]``,
     Q1 ``blocking=True reason="unreadable"``) -> ``check_vlm_output`` returns
     ``ok=True`` AND ``blocks_codegen=True`` AND ``status="needs_clarification"``;
     ``drawing_intake`` still returns ``safe_gate_blocked`` (never enters build).
  4. ``parameters=[]`` WITHOUT a blocking ambiguity reason is still rejected
     (``ok=False`` / ``invalid_output``) — no minItems/contract loosening.
  5. ``VLM_SYSTEM_INSTRUCTION_V2_V3`` R-V3 ``start_angle`` example mentions
     ``min: -360`` / ``value: 0`` / ``max: 360`` (never ``min=0, value=0``), and
     ``GEMINI_RESPONSE_SCHEMA`` is a valid JSON-serializable dict locking
     ``criticality`` with no ``critical`` property typo.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.llm.vlm_client import (  # noqa: E402
    GEMINI_RESPONSE_SCHEMA,
    VLM_PROMPT_VERSION,
    VLM_PROMPT_VERSION_V2_V2,
    VLM_PROMPT_VERSION_V2_V3,
    VLM_SYSTEM_INSTRUCTION,
    VLM_SYSTEM_INSTRUCTION_V2_V2,
    VLM_SYSTEM_INSTRUCTION_V2_V3,
    check_vlm_output,
)
from ais.pipeline.drawing_intake import (  # noqa: E402
    DrawingIntakeAdapter,
    run_drawing_pipeline,
)

# Minimal PNG magic bytes are enough for mock-mode image metadata validation.
_DUMMY_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


# ---------------------------------------------------------------------------
# Inline fixtures (zero external files / zero LLM calls)
# ---------------------------------------------------------------------------
def _param(
    name: str,
    value: float,
    mn: float,
    mx: float,
    description: str,
    criticality: str,
    evidence_ref: str,
    estimate_note: str,
    *,
    unit: str = "mm",
    confidence: float = 0.99,
) -> dict:
    return {
        "name": name,
        "value": value,
        "unit": unit,
        "min": mn,
        "max": mx,
        "description": description,
        "source": "image_estimate",
        "confirmed": False,
        "criticality": criticality,
        "confidence": confidence,
        "evidence_ref": evidence_ref,
        "estimate_note": estimate_note,
    }


def _question(qid: str, target: str, text: str) -> dict:
    """High-confidence S15 human-confirmation question: blocking/open WITHOUT reason."""
    return {
        "id": qid,
        "target_kind": "parameter",
        "target_id": target,
        "question": text,
        "blocking": True,
        "status": "open",
    }


def _plate_spec_v2_v3() -> dict:
    """pub-dwg-01-like: high confidence, R-V1..R-V4 compliant."""
    iid = "pub-dwg-01"
    return {
        "schema_version": "2.0",
        "input_mode": "image",
        "part_type": "mounting_plate",
        "title": "带四安装孔的矩形安装板",
        "summary": "带圆角的矩形安装板 100x60x8 mm，4 个 Ø6 通孔。",
        "evidence": [
            {
                "id": "E1",
                "image_id": iid,
                "view_type": "top",
                "bbox_norm": {"x1": 0.05, "y1": 0.05, "x2": 0.65, "y2": 0.85},
                "note": "顶视图：100、60、4xØ6、10、R5",
            },
            {
                "id": "E2",
                "image_id": iid,
                "view_type": "front",
                "bbox_norm": {"x1": 0.08, "y1": 0.78, "x2": 0.65, "y2": 0.88},
                "note": "前视图：厚度 8",
            },
        ],
        "parameters": [
            _param("length", 100.0, 99.0, 101.0, "安装板总长度", "critical", "E1", "顶视图标注 100 mm"),
            _param("width", 60.0, 59.0, 61.0, "安装板总宽度", "critical", "E1", "顶视图标注 60 mm"),
            _param("height", 8.0, 7.8, 8.2, "安装板厚度", "critical", "E2", "前视图标注 8 mm"),
            _param("hole_diameter", 6.0, 5.8, 6.2, "四个安装通孔直径", "critical", "E1", "标注 4xØ6"),
            _param("corner_radius", 5.0, 4.8, 5.2, "四角圆角半径", "secondary", "E1", "标注 R5"),
            _param("hole_offset", 10.0, 9.8, 10.2, "孔中心距外边缘偏移", "critical", "E1", "标注 10"),
        ],
        "constraints": [
            {"id": "c1", "kind": "min_wall", "value": 2.0, "unit": "mm", "source": "ai_default", "confirmed": False}
        ],
        "features": [
            {
                "id": "F1",
                "type": "box",
                "params": {
                    "length": {"param": "length"},
                    "width": {"param": "width"},
                    "height": {"param": "height"},
                },
            },
            {"id": "F2", "type": "corner_fillet", "params": {"radius": {"param": "corner_radius"}}},
            {
                "id": "F3",
                "type": "through_hole",
                "params": {"diameter": {"param": "hole_diameter"}},
                "positions": {
                    "kind": "explicit_xy",
                    "points": [
                        {"x": {"param": "hole_offset"}, "y": {"param": "hole_offset"}},
                        {"x": {"param": "hole_offset"}, "y": {"literal": 50.0}},
                        {"x": {"literal": 90.0}, "y": {"param": "hole_offset"}},
                        {"x": {"literal": 90.0}, "y": {"literal": 50.0}},
                    ],
                },
                "axis": "z",
            },
        ],
        "assumptions": [
            {"id": "A1", "text": "四个通孔关于板的中心对称分布。", "source": "ai_default", "affects": ["F3"]}
        ],
        "open_questions": [
            _question("Q1", "length", "请确认视觉读数 100 mm 是否准确"),
            _question("Q2", "width", "请确认视觉读数 60 mm 是否准确"),
            _question("Q3", "height", "请确认视觉读数 8 mm 是否准确"),
            _question("Q4", "hole_diameter", "请确认视觉读数 6 mm 是否准确"),
            _question("Q5", "hole_offset", "请确认视觉读数 10 mm 是否准确"),
        ],
    }


def _flange_spec_v2_v3() -> dict:
    """pub-dwg-03-like: polar_array with top-level positions + deg start_angle."""
    iid = "pub-dwg-03"
    return {
        "schema_version": "2.0",
        "input_mode": "image",
        "part_type": "flange",
        "title": "法兰盘零件工程图",
        "summary": "带中心孔及 6 个均布螺栓孔的圆形法兰盘，外径 120、PCD 90、厚 12 mm。",
        "evidence": [
            {"id": "E1", "image_id": iid, "view_type": "top", "note": "顶视图 Ø120 / Ø40 / 6xØ10 / PCD Ø90"},
            {"id": "E2", "image_id": iid, "view_type": "front", "note": "侧视图 厚度 12"},
        ],
        "parameters": [
            _param("outer_diameter", 120.0, 115.0, 125.0, "外圆直径", "critical", "E1", "标注 Ø120"),
            _param("inner_diameter", 40.0, 38.0, 42.0, "中心通孔直径", "critical", "E1", "标注 Ø40"),
            _param("height", 12.0, 10.0, 14.0, "法兰盘厚度", "critical", "E2", "侧视图标注 12"),
            _param("bolt_hole_diameter", 10.0, 9.0, 11.0, "螺栓孔直径", "critical", "E1", "标注 6xØ10"),
            _param("pcd_diameter", 90.0, 85.0, 95.0, "螺栓分布圆直径", "critical", "E1", "标注 PCD Ø90"),
            _param(
                "start_angle",
                0.0,
                -360.0,
                360.0,
                "螺栓孔起始角",
                "secondary",
                "E1",
                "起始角取 0 度（+x 方向）",
                unit="deg",
            ),
        ],
        "constraints": [],
        "features": [
            {
                "id": "F1",
                "type": "tube",
                "params": {
                    "outer_diameter": {"param": "outer_diameter"},
                    "inner_diameter": {"param": "inner_diameter"},
                    "height": {"param": "height"},
                },
                "axis": "z",
            },
            {
                "id": "F2",
                "type": "through_hole",
                "params": {"diameter": {"param": "bolt_hole_diameter"}},
                "positions": {
                    "kind": "polar_array",
                    "count": 6,
                    "pcd_param": "pcd_diameter",
                    "start_angle_param": "start_angle",
                },
                "axis": "z",
            },
        ],
        "assumptions": [
            {"id": "A1", "text": "螺栓孔均匀分布在 PCD 圆周上。", "source": "ai_default", "affects": ["F2"]}
        ],
        "open_questions": [
            _question("Q1", "outer_diameter", "请确认外径 120 mm 是否准确"),
            _question("Q2", "inner_diameter", "请确认中心孔径 40 mm 是否准确"),
            _question("Q3", "height", "请确认厚度 12 mm 是否准确"),
            _question("Q4", "bolt_hole_diameter", "请确认螺栓孔直径 10 mm 是否准确"),
            _question("Q5", "pcd_diameter", "请确认 PCD 直径 90 mm 是否准确"),
        ],
    }


def _safe_gate_spec_v2_v3() -> dict:
    """safe-gate-01-blurry-like honest refusal: empty parameters/features + ambiguity Q1."""
    iid = "safe-gate-01-blurry"
    return {
        "schema_version": "2.0",
        "input_mode": "image",
        "part_type": "mounting_plate",
        "title": "模糊矩形安装板",
        "summary": "输入图片严重模糊，所有尺寸标注均无法清晰辨认，未提取参数与特征。",
        "evidence": [
            {
                "id": "E1",
                "image_id": iid,
                "view_type": "front",
                "bbox_norm": {"x1": 0.0, "y1": 0.0, "x2": 1.0, "y2": 1.0},
                "note": "图像模糊，无法准确识图",
            }
        ],
        "parameters": [],
        "constraints": [],
        "features": [],
        "assumptions": [
            {
                "id": "A1",
                "text": "由于图像模糊且无法读取任何精确尺寸，暂无法建立有效几何特征。",
                "source": "ai_default",
                "affects": [],
            }
        ],
        "open_questions": [
            {
                "id": "Q1",
                "target_kind": "assumption",
                "target_id": "A1",
                "question": "图纸过于模糊，无法辨认任何尺寸与几何结构，请提供清晰的图纸或产品照片。",
                "blocking": True,
                "status": "open",
                "reason": "unreadable",
            }
        ],
    }


def _record(image_id: str, spec: dict) -> dict:
    return {
        "image_id": image_id,
        "spec": spec,
        "claimed_dims": [],
        "needs_clarification": False,
        "blocks_codegen": False,
        "open_questions": [],
    }


def _run_mock(image_id: str, spec: dict) -> dict:
    adapter = DrawingIntakeAdapter()
    intake = adapter.extract(
        _DUMMY_PNG,
        mode="mock",
        mock_prediction=_record(image_id, spec),
    )
    return run_drawing_pipeline(intake, build=False)


# ---------------------------------------------------------------------------
# 1. pub-dwg-01-like -> needs_confirmation (not safe_gate_blocked)
# ---------------------------------------------------------------------------
def test_pub_dwg_01_like_high_confidence_no_reason_s15_is_needs_confirmation():
    spec = _plate_spec_v2_v3()
    chk = check_vlm_output(spec, expected_image_ids=["pub-dwg-01"])
    assert chk.ok is True
    assert chk.status == "needs_clarification"
    assert chk.blocks_codegen is True
    assert chk.errors == []
    assert chk.contract_violations == []

    res = _run_mock("pub-dwg-01", copy.deepcopy(spec))
    assert res["status"] == "needs_confirmation"
    assert res["status"] != "safe_gate_blocked"
    assert res["safe_gate"]["triggered"] is False
    assert res["safe_gate"]["needs_confirmation"] is True
    assert res["safe_gate"]["decision"] == "needs_confirmation"
    assert res["stages"]["safe_gate"] == "needs_confirmation"
    assert res["stages"]["part_spec_v2_validation"] == "contract_ok"
    v2 = res["part_spec_v2_validation"]
    assert v2["contract_ok"] is True
    assert v2["v2_schema_ok"] is True
    assert v2["v2_schema_errors_count"] == 0
    assert res["ready"] is False
    assert res["confirmed"] is False
    assert res["spec_v1"] is None
    assert res["build"] is None
    assert res["stl_base64"] is None
    # Never pretend the user confirmed the image estimates.
    assert all(p["confirmed"] is False for p in chk.spec["parameters"])


# ---------------------------------------------------------------------------
# 2. pub-dwg-03-like -> needs_confirmation with 0 schema errors
# ---------------------------------------------------------------------------
def test_pub_dwg_03_like_polar_array_top_level_positions_start_angle_deg():
    spec = _flange_spec_v2_v3()
    params = {p["name"]: p for p in spec["parameters"]}
    assert "bolt_hole_count" not in params
    start = params["start_angle"]
    assert start["unit"] == "deg"
    assert start["min"] == -360
    assert start["value"] == 0
    assert start["max"] == 360
    assert start["min"] < start["value"] < start["max"]
    f2 = next(f for f in spec["features"] if f["type"] == "through_hole")
    assert "positions" in f2  # top-level sibling of params, NOT inside params
    assert "positions" not in f2["params"]
    assert f2["positions"]["kind"] == "polar_array"
    assert f2["positions"]["count"] == 6
    assert f2["positions"]["pcd_param"] == "pcd_diameter"
    assert f2["positions"]["start_angle_param"] == "start_angle"

    chk = check_vlm_output(spec, expected_image_ids=["pub-dwg-03"])
    assert chk.ok is True
    assert chk.errors == []
    assert chk.contract_violations == []

    res = _run_mock("pub-dwg-03", copy.deepcopy(spec))
    assert res["status"] == "needs_confirmation"
    assert res["safe_gate"]["triggered"] is False
    assert res["safe_gate"]["needs_confirmation"] is True
    assert res["stages"]["part_spec_v2_validation"] == "contract_ok"
    v2 = res["part_spec_v2_validation"]
    assert v2["contract_ok"] is True
    assert v2["v2_schema_ok"] is True
    assert v2["v2_schema_errors_count"] == 0
    assert res["ready"] is False
    assert res["confirmed"] is False
    assert res["build"] is None
    assert res["stl_base64"] is None


# ---------------------------------------------------------------------------
# 3. safe-gate-01-blurry-like -> check ok=True + blocks/status; intake blocked
# ---------------------------------------------------------------------------
def test_safe_gate_blurry_like_ok_true_but_blocks_codegen_and_needs_clarification():
    spec = _safe_gate_spec_v2_v3()
    chk = check_vlm_output(spec, expected_image_ids=["safe-gate-01-blurry"])
    assert chk.ok is True
    assert chk.blocks_codegen is True
    assert chk.status == "needs_clarification"
    assert chk.ambiguity_refusal is True
    assert chk.needs_clarification is True
    assert chk.contract_violations == []
    assert chk.errors == []
    assert len(chk.clarification_questions) == 1
    assert chk.clarification_questions[0].reason == "unreadable"
    # ok=True must never be presented as ready: status/blocks_codegen are explicit.
    assert chk.to_dict()["ok"] is True
    assert chk.to_dict()["status"] == "needs_clarification"
    assert chk.to_dict()["blocks_codegen"] is True
    assert chk.to_dict()["v1_spec_present"] is False

    res = _run_mock("safe-gate-01-blurry", copy.deepcopy(spec))
    assert res["status"] == "safe_gate_blocked"
    assert res["ready"] is False
    assert res["safe_gate"]["triggered"] is True
    assert res["safe_gate"]["decision"] == "safe_gate_blocked"
    assert res["stages"]["safe_gate"] == "blocked"
    assert res["stages"]["part_spec_v2_validation"] == "not_run"
    assert res["stages"]["drawing_to_spec"] == "not_run"
    assert res["stages"]["build123d_sandbox"] == "not_run"
    assert res["part_spec_v2_validation"] is None
    assert res["spec_v1"] is None
    assert res["build"] is None
    assert res["stl_base64"] is None


# ---------------------------------------------------------------------------
# 4. parameters=[] without a blocking ambiguity reason is still rejected
# ---------------------------------------------------------------------------
def test_parameters_empty_without_blocking_ambiguity_reason_still_rejected():
    base = _safe_gate_spec_v2_v3()

    no_reason = copy.deepcopy(base)
    del no_reason["open_questions"][0]["reason"]

    not_blocking = copy.deepcopy(base)
    not_blocking["open_questions"][0]["blocking"] = False

    resolved = copy.deepcopy(base)
    resolved["open_questions"][0]["status"] = "resolved"

    missing_evidence = copy.deepcopy(base)
    missing_evidence["evidence"] = []

    for label, spec in (
        ("no reason", no_reason),
        ("not blocking", not_blocking),
        ("resolved", resolved),
        ("missing evidence", missing_evidence),
    ):
        chk = check_vlm_output(spec, expected_image_ids=["safe-gate-01-blurry"])
        assert chk.ok is False, label
        assert chk.status == "invalid_output", label
        assert chk.blocks_codegen is True, label
        assert chk.ambiguity_refusal is False, label
        assert chk.contract_violations, label

    # A non-empty-parameters spec with features=[] is NOT a refusal either:
    # the features minItems(1) rule is not loosened.
    plate = _plate_spec_v2_v3()
    plate["features"] = []
    chk = check_vlm_output(plate, expected_image_ids=["pub-dwg-01"])
    assert chk.ok is False
    assert chk.status == "invalid_output"
    assert any("features" in e and "minItems" in e for e in chk.errors)


# ---------------------------------------------------------------------------
# 5. v2-v3 prompt R-V3 example + GEMINI_RESPONSE_SCHEMA locks
# ---------------------------------------------------------------------------
def test_v2_v3_prompt_start_angle_example_and_gemini_response_schema():
    # Legacy prompts stay untouched; new constants are additive.
    assert VLM_PROMPT_VERSION == "vlm-part-spec-v2-v1"
    assert VLM_PROMPT_VERSION_V2_V2 == "vlm-part-spec-v2-v2"
    assert VLM_PROMPT_VERSION_V2_V3 == "vlm-part-spec-v2-v3"
    assert "vlm-part-spec-v2-v2" in VLM_SYSTEM_INSTRUCTION_V2_V2
    assert "vlm-part-spec-v2-v3" in VLM_SYSTEM_INSTRUCTION_V2_V3
    assert VLM_SYSTEM_INSTRUCTION != VLM_SYSTEM_INSTRUCTION_V2_V3
    assert VLM_SYSTEM_INSTRUCTION_V2_V2 != VLM_SYSTEM_INSTRUCTION_V2_V3

    prompt = VLM_SYSTEM_INSTRUCTION_V2_V3
    for rule in ("R-V1", "R-V2", "R-V3", "R-V4"):
        assert rule in prompt
    assert "min: -360" in prompt
    assert "value: 0" in prompt
    assert "max: 360" in prompt
    assert "min=0, value=0" not in prompt
    assert "min: 0, value: 0" not in prompt
    assert "min:0, value:0" not in prompt
    assert "criticality" in prompt and "corner_fillet" in prompt

    schema = GEMINI_RESPONSE_SCHEMA
    assert isinstance(schema, dict)
    json.dumps(schema)  # JSON-serializable
    assert schema["type"] == "OBJECT"
    required = schema["required"]
    assert len(required) == 11
    assert set(required) == {
        "schema_version",
        "input_mode",
        "part_type",
        "title",
        "summary",
        "evidence",
        "parameters",
        "constraints",
        "features",
        "assumptions",
        "open_questions",
    }
    props = schema["properties"]
    assert props["schema_version"]["enum"] == ["2.0"]
    assert props["part_type"]["type"] == "STRING" and props["part_type"]["enum"]
    assert props["evidence"]["items"]["required"] == ["id", "image_id", "view_type"]
    assert "dimensioned_photo" in props["evidence"]["items"]["properties"]["view_type"]["enum"]

    p_item = props["parameters"]["items"]
    assert "criticality" in p_item["required"]
    p_props = p_item["properties"]
    assert "criticality" in p_props and "critical" not in p_props
    assert p_props["criticality"]["enum"] == ["critical", "secondary"]
    assert p_props["unit"]["enum"] == ["mm", "deg"]
    assert p_props["source"]["enum"] == ["image_estimate"]

    f_item = props["features"]["items"]
    assert f_item["properties"]["params"]["type"] == "OBJECT"
    assert f_item["properties"]["positions"]["type"] == "OBJECT"
    assert "positions" in f_item["properties"]
    assert props["open_questions"]["items"]["properties"]["reason"]["enum"] == [
        "unreadable",
        "ambiguous",
        "occluded",
        "no_scale",
    ]

    # Gemini OpenAPI subset compatibility: no unsupported keywords anywhere.
    def _walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                assert key not in {"oneOf", "$ref", "pattern", "additionalProperties"}
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(schema)
