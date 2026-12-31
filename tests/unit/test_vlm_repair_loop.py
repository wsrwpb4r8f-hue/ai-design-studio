"""Unit tests for the approved 1-round VLM error-feedback repair loop (Pachat #394).

All fixtures are inline; zero external files, zero network / paid API calls.
Covers the 4 mandatory corrections and the required test list:

  1. Round 1 invalid JSON (truncated / non-JSON) → exactly 1 repair carrying the
     SAME image + image_id → valid repaired JSON passes; ``attempts`` preserves
     BOTH rounds' raw text + SHA-256 + check result (Correction 4).
  2. Round 1 error + Round 2 still has an error → ``repair_rounds=1``,
     ``repaired_ok=False``, final ``drawing_intake`` status never enters build
     (``safe_gate_blocked`` / ``blocks_codegen=True``), no Round 3.
  3. Round 1 error + Round 2 turns into an honest ambiguity refusal
     (``parameters=[]``, blocking ``reason="unreadable"``, ``ambiguity_refusal=True``)
     → ``repaired_ok=False`` and final status is ``safe_gate_blocked`` (Correction 2).
  4. ``max_repairs=2`` / ``-1`` / bool / non-int → immediate ``ValueError``
     (Correction 3); only 0 or 1 allowed.
  5. ``pub-dwg-03`` Round 1 ``view_type="side"`` → Round 2 ``"front"`` →
     ``repair_rounds=1``, ``repaired_ok=True``, contract_violations=0, errors=0,
     final status ``needs_confirmation``; attempts length 2 with distinct SHA-256s.
  6. ``safe-gate-01-blurry`` Round 1 ``ambiguity_refusal=True`` → short-circuits
     (``repair_rounds=0``, repair call count == 0, no repair call made), final
     status ``safe_gate_blocked``.
  7. ``GEMINI_RESPONSE_SCHEMA_EXPERIMENTAL is True`` and ``GEMINI_RESPONSE_SCHEMA``
     still exists/intact (Correction 1 schema-marking).
  8. ``pub-dwg-01`` Round 1 clean (0 errors) → ``repair_rounds=0``, final status
     ``needs_confirmation``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.llm.vlm_client import (  # noqa: E402
    GEMINI_RESPONSE_SCHEMA,
    GEMINI_RESPONSE_SCHEMA_EXPERIMENTAL,
    VLM_SYSTEM_INSTRUCTION_V2_V3,
    VLMAttemptRecord,
    VLMOutputCheck,
    VLMRepairResult,
    build_vlm_repair_messages,
    check_vlm_output,
    run_vlm_with_one_repair,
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


def _plate_spec(image_id: str = "pub-dwg-01") -> dict:
    """pub-dwg-01-like: high confidence, R-V1..R-V4 compliant, 0 errors."""
    return {
        "schema_version": "2.0",
        "input_mode": "image",
        "part_type": "mounting_plate",
        "title": "带四安装孔的矩形安装板",
        "summary": "带圆角的矩形安装板 100x60x8 mm，4 个 Ø6 通孔。",
        "evidence": [
            {
                "id": "E1",
                "image_id": image_id,
                "view_type": "top",
                "bbox_norm": {"x1": 0.05, "y1": 0.05, "x2": 0.65, "y2": 0.85},
                "note": "顶视图：100、60、4xØ6、10、R5",
            },
            {
                "id": "E2",
                "image_id": image_id,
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


def _flange_spec(image_id: str = "pub-dwg-03", *, e2_view_type: str = "front") -> dict:
    """pub-dwg-03-like flange; ``e2_view_type="side"`` is out-of-enum on purpose."""
    return {
        "schema_version": "2.0",
        "input_mode": "image",
        "part_type": "flange",
        "title": "法兰盘零件工程图",
        "summary": "带中心孔及 6 个均布螺栓孔的圆形法兰盘，外径 120、PCD 90、厚 12 mm。",
        "evidence": [
            {"id": "E1", "image_id": image_id, "view_type": "top", "note": "顶视图 Ø120 / Ø40 / 6xØ10 / PCD Ø90"},
            {"id": "E2", "image_id": image_id, "view_type": e2_view_type, "note": "侧视图 厚度 12"},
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


def _blurry_spec(image_id: str = "safe-gate-01-blurry") -> dict:
    """Honest refusal: empty parameters/features + blocking ambiguity Q1 (unreadable)."""
    return {
        "schema_version": "2.0",
        "input_mode": "image",
        "part_type": "mounting_plate",
        "title": "模糊矩形安装板",
        "summary": "输入图片严重模糊，所有尺寸标注均无法清晰辨认，未提取参数与特征。",
        "evidence": [
            {
                "id": "E1",
                "image_id": image_id,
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


def _run_mock_repair(round1: object, round2: object) -> tuple[object, dict]:
    """Run the mock + repair_raw_prediction wiring through the full drawing pipeline."""
    adapter = DrawingIntakeAdapter()
    intake = adapter.extract(
        _DUMMY_PNG,
        mode="mock",
        mock_prediction=round1,
        repair_raw_prediction=round2,
    )
    res = run_drawing_pipeline(intake, build=False)
    return intake, res


# ---------------------------------------------------------------------------
# 1. build_vlm_repair_messages: system + prev_output + violations + errors + 3 constraints
# ---------------------------------------------------------------------------
def test_build_vlm_repair_messages_carries_system_prev_output_violations_errors_constraints_and_image():
    payload = build_vlm_repair_messages(
        "RAW_PREV_OUTPUT",
        ["parameters[length].evidence_ref: bad"],
        ["$.evidence[1].view_type: value 'side' not in enum"],
        image_id="img-9",
        image_payload={"b64": "abc"},
        image_bytes=b"PNGDATA",
        image_url="https://example.invalid/img.png",
    )
    assert payload["system"] == VLM_SYSTEM_INSTRUCTION_V2_V3
    assert payload["messages"][0] == {"role": "system", "content": VLM_SYSTEM_INSTRUCTION_V2_V3}
    assert payload["image_id"] == "img-9"
    assert payload["image"]["image_id"] == "img-9"
    assert payload["image"]["image_payload"] == {"b64": "abc"}
    assert payload["image"]["image_bytes"] == b"PNGDATA"
    assert payload["image"]["image_url"] == "https://example.invalid/img.png"
    assert payload["image_payload"] == {"b64": "abc"}
    assert payload["image_bytes"] == b"PNGDATA"
    assert payload["image_url"] == "https://example.invalid/img.png"
    user = payload["messages"][1]["content"]
    assert "RAW_PREV_OUTPUT" in user  # prev_output verbatim
    assert "parameters[length].evidence_ref: bad" in user  # contract_violations verbatim
    assert "$.evidence[1].view_type: value 'side' not in enum" in user  # errors verbatim
    for token in (
        "confirmed=false",
        'source="image_estimate"',
        'view_type="side"',
        "note",
        "only fix listed violations",
        "never alter already-correct dimensions",
        "replace out-of-enum values with the closest valid enum",
        "keep original note",
    ):
        assert token in user, token
    assert len(payload["constraints"]) == 3
    with pytest.raises(ValueError):
        build_vlm_repair_messages("x", [], [], image_id="")


# ---------------------------------------------------------------------------
# 2. Round 1 invalid JSON → 1 repair with same image & image_id → valid pass
# ---------------------------------------------------------------------------
def test_round1_invalid_json_triggers_one_repair_same_image_and_preserves_both_attempts():
    repaired = _plate_spec("repair-01")
    round1_raw = '{"schema_version": "2.0", "parameters": [{"name": "length", "value": 10'
    round2_raw = json.dumps(repaired, ensure_ascii=False)
    calls: list[dict] = []

    def fake_call_vlm(**kwargs):
        calls.append(dict(kwargs))
        return round1_raw if kwargs["round_index"] == 1 else round2_raw

    image_payload = {
        "filename": "dwg.png",
        "mime_type": "image/png",
        "sha256": "a" * 64,
        "size_bytes": len(_DUMMY_PNG),
    }
    result = run_vlm_with_one_repair(
        fake_call_vlm,
        image_id="repair-01",
        image_payload=image_payload,
        image_bytes=_DUMMY_PNG,
        max_repairs=1,
    )
    assert isinstance(result, VLMRepairResult)
    assert result.repair_rounds == 1
    assert result.repaired_ok is True
    assert result.valid_clean is True
    assert result.call_count == 2
    assert len(calls) == 2

    # Round 1: v2-v3 system + image + image_id.
    assert calls[0]["system"] == VLM_SYSTEM_INSTRUCTION_V2_V3
    assert calls[0]["image_id"] == "repair-01"
    assert calls[0]["image_payload"] == image_payload
    assert calls[0]["image_bytes"] == _DUMMY_PNG
    assert calls[0]["messages"][0]["content"] == VLM_SYSTEM_INSTRUCTION_V2_V3

    # Repair round: SAME image/payload/image_id/system, plus raw prev output + feedback.
    assert calls[1]["system"] == VLM_SYSTEM_INSTRUCTION_V2_V3
    assert calls[1]["image_id"] == "repair-01"
    assert calls[1]["image_payload"] == image_payload
    assert calls[1]["image_bytes"] == _DUMMY_PNG
    assert calls[1]["image"]["image_id"] == "repair-01"
    assert calls[1]["messages"][0]["content"] == VLM_SYSTEM_INSTRUCTION_V2_V3
    repair_user = calls[1]["messages"][1]["content"]
    assert round1_raw in repair_user  # prev_output verbatim
    assert "invalid_json" in repair_user  # errors
    assert 'confirmed=false' in repair_user
    assert 'source="image_estimate"' in repair_user
    assert "side" in repair_user and "note" in repair_user

    # Both attempts preserved (Correction 4): raw text + SHA-256 + check result.
    assert len(result.attempts) == 2
    a1, a2 = result.attempts
    assert isinstance(a1, VLMAttemptRecord) and isinstance(a2, VLMAttemptRecord)
    assert a1.round_index == 1 and a2.round_index == 2
    assert a1.raw_output == round1_raw and a1.raw_text == round1_raw
    assert a1.sha256 == hashlib.sha256(round1_raw.encode("utf-8")).hexdigest()
    assert a2.raw_output == round2_raw and a2.raw_text == round2_raw
    assert a2.sha256 == hashlib.sha256(round2_raw.encode("utf-8")).hexdigest()
    assert a1.sha256 != a2.sha256
    assert isinstance(a1.check, VLMOutputCheck) and a1.check.ok is False
    assert a1.check.errors and "invalid_json" in a1.check.errors[0]
    assert a1.parse_ok is False
    assert a2.check.ok is True and a2.check.errors == [] and a2.check.contract_violations == []
    assert result.final_check is a2.check
    d = result.to_dict()
    assert [x["sha256"] for x in d["attempts"]] == [a1.sha256, a2.sha256]
    assert [x["raw_output"] for x in d["attempts"]] == [round1_raw, round2_raw]

    # End-to-end mock wiring: invalid JSON round 1 repaired to valid plate spec.
    intake, res = _run_mock_repair(round1_raw, repaired)
    assert intake.repair is not None
    assert res["repair_rounds"] == 1 and res["repaired_ok"] is True
    assert res["status"] == "needs_confirmation"
    assert res["repair"]["attempts"][0]["raw_output"] == round1_raw
    assert res["repair"]["attempts"][1]["raw_output"] == json.dumps(
        repaired, ensure_ascii=False, sort_keys=True
    )


# ---------------------------------------------------------------------------
# 3. Round 1 error + Round 2 still failing → repaired_ok=False, no Round 3, no build
# ---------------------------------------------------------------------------
def test_round2_still_failing_never_enters_build_and_never_retries_round3():
    broken = _flange_spec("pub-dwg-03", e2_view_type="side")
    chk = check_vlm_output(broken, expected_image_ids=["pub-dwg-03"])
    assert chk.ok is False and chk.errors and chk.contract_violations == []

    # Direct function: exactly two calls (round 1 + the single repair), never a 3rd.
    round_indices: list[int] = []

    def fake_call_vlm(**kwargs):
        round_indices.append(kwargs["round_index"])
        return json.dumps(broken, ensure_ascii=False)

    direct = run_vlm_with_one_repair(fake_call_vlm, image_id="pub-dwg-03", max_repairs=1)
    assert round_indices == [1, 2]
    assert direct.repair_rounds == 1
    assert direct.repaired_ok is False
    assert direct.valid_clean is False
    assert len(direct.attempts) == 2
    assert direct.call_count == 2
    assert direct.repair_call_count == 1

    # Full drawing_intake wiring: fails closed via safe_gate_blocked, never builds.
    _intake, res = _run_mock_repair(copy.deepcopy(broken), copy.deepcopy(broken))
    assert res["repair"]["repair_rounds"] == 1
    assert res["repair"]["repaired_ok"] is False
    assert res["repair_rounds"] == 1 and res["repaired_ok"] is False
    assert res["repair"]["call_count"] == 2
    assert res["repair"]["repair_call_count"] == 1
    assert len(res["repair"]["attempts"]) == 2  # no Round 3
    assert res["status"] == "safe_gate_blocked"
    assert res["ready"] is False
    assert res["safe_gate"]["triggered"] is True
    assert res["safe_gate"]["blocks_codegen"] is True
    assert res["stages"]["safe_gate"] == "blocked"
    assert res["stages"]["drawing_to_spec"] == "not_run"
    assert res["stages"]["build123d_sandbox"] == "not_run"
    assert res["spec_v1"] is None and res["build"] is None and res["stl_base64"] is None


# ---------------------------------------------------------------------------
# 4. Round 2 turning into an ambiguity refusal is NOT repaired_ok → safe_gate_blocked
# ---------------------------------------------------------------------------
def test_round2_turning_into_ambiguity_refusal_is_not_repaired_ok_and_lands_safe_gate_blocked():
    broken = _flange_spec("pub-dwg-03", e2_view_type="side")
    refusal = _blurry_spec("pub-dwg-03")
    refusal_chk = check_vlm_output(refusal, expected_image_ids=["pub-dwg-03"])
    assert refusal_chk.ambiguity_refusal is True
    assert refusal_chk.ok is True
    assert refusal_chk.blocks_codegen is True
    assert refusal_chk.errors == [] and refusal_chk.contract_violations == []

    # Direct function: Round 2 is a refusal → repaired_ok MUST be False.
    round_indices: list[int] = []
    outputs = [json.dumps(broken, ensure_ascii=False), json.dumps(refusal, ensure_ascii=False)]

    def fake_call_vlm(**kwargs):
        round_indices.append(kwargs["round_index"])
        return outputs[kwargs["round_index"] - 1]

    direct = run_vlm_with_one_repair(fake_call_vlm, image_id="pub-dwg-03", max_repairs=1)
    assert round_indices == [1, 2]
    assert direct.repair_rounds == 1
    assert direct.repaired_ok is False  # Correction 2: refusal is never a repair success
    assert direct.valid_clean is False
    assert direct.ambiguity_refusal is True
    assert direct.final_check.ambiguity_refusal is True
    assert direct.final_check.ok is True
    assert direct.final_check.blocks_codegen is True
    assert len(direct.attempts) == 2
    assert direct.attempts[0].check.ambiguity_refusal is False
    assert direct.attempts[1].check.ambiguity_refusal is True

    # Full drawing_intake wiring: final status owned by safe_gate → safe_gate_blocked.
    _intake, res = _run_mock_repair(copy.deepcopy(broken), copy.deepcopy(refusal))
    assert res["repair"]["repair_rounds"] == 1
    assert res["repair"]["repaired_ok"] is False
    assert res["repair"]["ambiguity_refusal"] is True
    assert res["repair"]["valid_clean"] is False
    assert res["repair_rounds"] == 1 and res["repaired_ok"] is False
    assert res["status"] == "safe_gate_blocked"
    assert res["ready"] is False
    assert res["safe_gate"]["triggered"] is True
    assert res["safe_gate"]["blocks_codegen"] is True
    assert res["stages"]["safe_gate"] == "blocked"
    assert res["stages"]["build123d_sandbox"] == "not_run"
    assert res["spec_v1"] is None and res["build"] is None and res["stl_base64"] is None


# ---------------------------------------------------------------------------
# 5. max_repairs ONLY allows 0 or 1 (Correction 3)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad", [2, -1, 3, True, False, 1.0, "1", None])
def test_max_repairs_only_allows_0_or_1_else_immediate_value_error(bad):
    calls: list[dict] = []

    def fake_call_vlm(**kwargs):
        calls.append(dict(kwargs))
        return json.dumps(_plate_spec("pub-dwg-01"), ensure_ascii=False)

    with pytest.raises(ValueError):
        run_vlm_with_one_repair(fake_call_vlm, image_id="pub-dwg-01", max_repairs=bad)
    assert calls == []  # raised immediately, before any call_vlm invocation


def test_max_repairs_zero_runs_only_round1():
    broken = _flange_spec("pub-dwg-03", e2_view_type="side")
    calls: list[int] = []

    def fake_call_vlm(**kwargs):
        calls.append(kwargs["round_index"])
        return json.dumps(broken, ensure_ascii=False)

    result = run_vlm_with_one_repair(fake_call_vlm, image_id="pub-dwg-03", max_repairs=0)
    assert calls == [1]
    assert result.repair_rounds == 0
    assert result.repaired_ok is False
    assert result.call_count == 1
    assert len(result.attempts) == 1


# ---------------------------------------------------------------------------
# 6. pub-dwg-03 side → front repair succeeds (0 errors, needs_confirmation)
# ---------------------------------------------------------------------------
def test_pub_dwg_03_side_to_front_repair_succeeds():
    r1 = _flange_spec("pub-dwg-03", e2_view_type="side")
    r2 = _flange_spec("pub-dwg-03", e2_view_type="front")
    c1 = check_vlm_output(r1, expected_image_ids=["pub-dwg-03"])
    c2 = check_vlm_output(r2, expected_image_ids=["pub-dwg-03"])
    assert c1.ok is False and c1.errors and c1.contract_violations == []
    assert c2.ok is True and c2.errors == [] and c2.contract_violations == []

    intake, res = _run_mock_repair(r1, r2)
    assert intake.repair is not None
    assert res["repair_rounds"] == 1 and res["repaired_ok"] is True
    assert res["repair"]["valid_clean"] is True
    assert res["repair"]["call_count"] == 2
    assert res["repair"]["repair_call_count"] == 1
    attempts = res["repair"]["attempts"]
    assert len(attempts) == 2
    assert attempts[0]["sha256"] != attempts[1]["sha256"]
    assert attempts[0]["raw_output"] != attempts[1]["raw_output"]
    # Round 1 invalid view_type, Round 2 fixed to front in final spec.
    assert attempts[0]["check"]["ok"] is False and attempts[0]["check"]["errors"]
    assert attempts[1]["check"]["ok"] is True
    assert attempts[1]["check"]["errors"] == []
    assert attempts[1]["check"]["contract_violations"] == []
    final_spec = res["part_spec_v2_validation"]
    assert final_spec["contract_ok"] is True
    assert final_spec["contract_violations"] == []
    assert final_spec["v2_schema_ok"] is True
    assert final_spec["v2_schema_errors_count"] == 0
    assert res["status"] == "needs_confirmation"
    assert res["safe_gate"]["triggered"] is False
    assert res["ready"] is False and res["confirmed"] is False
    assert res["build"] is None and res["stl_base64"] is None
    assert res["stages"]["build123d_sandbox"] == "not_run"


# ---------------------------------------------------------------------------
# 7. safe-gate-01-blurry short-circuits: repair_rounds=0, repair call count 0
# ---------------------------------------------------------------------------
def test_safe_gate_01_blurry_short_circuits_without_repair_call():
    refusal = _blurry_spec("safe-gate-01-blurry")
    would_be_repair = _plate_spec("pub-dwg-01")

    calls: list[int] = []

    def fake_call_vlm(**kwargs):
        calls.append(kwargs["round_index"])
        return json.dumps(refusal, ensure_ascii=False)

    direct = run_vlm_with_one_repair(fake_call_vlm, image_id="safe-gate-01-blurry", max_repairs=1)
    assert calls == [1]  # repair round never invoked
    assert direct.repair_rounds == 0
    assert direct.repaired_ok is False
    assert direct.call_count == 1
    assert direct.repair_call_count == 0
    assert direct.ambiguity_refusal is True
    assert direct.final_check.ambiguity_refusal is True
    assert len(direct.attempts) == 1

    # Even when a would-be repair output is supplied, mock wiring never uses it.
    _intake, res = _run_mock_repair(refusal, would_be_repair)
    assert res["repair_rounds"] == 0 and res["repaired_ok"] is False
    assert res["repair"]["repair_rounds"] == 0
    assert res["repair"]["call_count"] == 1
    assert res["repair"]["repair_call_count"] == 0
    assert len(res["repair"]["attempts"]) == 1
    assert res["repair"]["ambiguity_refusal"] is True
    assert res["status"] == "safe_gate_blocked"
    assert res["safe_gate"]["triggered"] is True
    assert res["stages"]["safe_gate"] == "blocked"
    assert res["stages"]["build123d_sandbox"] == "not_run"
    assert res["spec_v1"] is None and res["build"] is None and res["stl_base64"] is None


# ---------------------------------------------------------------------------
# 8. pub-dwg-01 clean Round 1 → 0 repairs, needs_confirmation
# ---------------------------------------------------------------------------
def test_pub_dwg_01_clean_round1_zero_repairs_needs_confirmation():
    plate = _plate_spec("pub-dwg-01")
    broken_alt = _flange_spec("pub-dwg-03", e2_view_type="side")  # must never be consumed

    _intake, res = _run_mock_repair(plate, broken_alt)
    assert res["repair_rounds"] == 0 and res["repaired_ok"] is False
    assert res["repair"]["valid_clean"] is True
    assert res["repair"]["call_count"] == 1
    assert res["repair"]["repair_call_count"] == 0
    assert len(res["repair"]["attempts"]) == 1
    assert res["status"] == "needs_confirmation"
    assert res["safe_gate"]["triggered"] is False
    assert res["safe_gate"]["needs_confirmation"] is True
    assert res["part_spec_v2_validation"]["contract_violations"] == []
    assert res["part_spec_v2_validation"]["v2_schema_errors_count"] == 0
    assert res["ready"] is False and res["confirmed"] is False
    assert res["build"] is None and res["stl_base64"] is None


# ---------------------------------------------------------------------------
# 9. GEMINI_RESPONSE_SCHEMA marked experimental/default-unused, kept intact
# ---------------------------------------------------------------------------
def test_gemini_response_schema_marked_experimental_and_kept_intact():
    assert GEMINI_RESPONSE_SCHEMA_EXPERIMENTAL is True
    assert isinstance(GEMINI_RESPONSE_SCHEMA, dict)
    json.dumps(GEMINI_RESPONSE_SCHEMA)  # JSON-serializable, not deleted
    assert GEMINI_RESPONSE_SCHEMA["type"] == "OBJECT"
    assert len(GEMINI_RESPONSE_SCHEMA["required"]) == 11
    assert "criticality" in GEMINI_RESPONSE_SCHEMA["properties"]["parameters"]["items"]["properties"]
