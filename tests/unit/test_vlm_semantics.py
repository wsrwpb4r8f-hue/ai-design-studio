"""Unit tests for the R-V5 VLM semantic gate + merged single-budget repair loop.

Pachat #402 (2027-01-01) approved spec — all fixtures inline, zero external
files, zero network / paid API calls.

Covered requirements:
  1. Correction 1 regression: a routine S15 reading-confirmation question
     (``blocking=True, status="open"``, "请确认...是否准确") does NOT cover an
     unreferenced structural parameter such as ``wall_thickness``.
  2. ``unmodeled_structural_dimension:`` blocking+open open_questions DO cover
     ``wall_thickness`` / ``fin_thickness`` / ``fin_pitch`` / ``base_thickness``.
  3. ``hole_inset`` referenced via ``positions.inset_param`` and ``pcd`` /
     ``start_angle`` via ``polar_array`` are NOT flagged.
  4. ``total_length`` unreferenced → ``warning`` only, ``ok=True``.
  5. ``evidence[].note`` "片间距 12, 片厚 2" missing from parameters → blocking.
  6. Documented Check B numeric-coincidence limitation (a different parameter
     that happens to share the same number can mask a missing reading).
  7. Merged repair budget stays strictly 1: structural + semantic blocking
     findings go into the SAME Round 2 message; semantic blocking newly
     appearing/remaining after Round 2 → ``repaired_ok=False`` and
     ``blocks_codegen=True`` via drawing_intake (safe_gate_blocked, no build),
     NO Round 3.
  8. ``VLM_SYSTEM_INSTRUCTION_V2_V4`` preserves the v2-v3 content, inserts the
     exact R-V5 paragraph before "只返回一个合法 JSON", and leaves the v2-v3
     constant hash untouched.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.llm.vlm_client import (  # noqa: E402
    VLM_PROMPT_VERSION_V2_V4,
    VLM_SYSTEM_INSTRUCTION_V2_V3,
    VLM_SYSTEM_INSTRUCTION_V2_V4,
    VLMSemanticFinding,
    VLMSemanticReport,
    build_vlm_repair_messages,
    check_vlm_output,
    check_vlm_semantics,
    run_vlm_with_one_repair,
)
from ais.pipeline.drawing_intake import (  # noqa: E402
    DrawingIntakeAdapter,
    run_drawing_pipeline,
)

_DUMMY_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

# Exact R-V5 paragraph approved in Pachat #402 (verbatim).
_EXPECTED_R_V5 = (
    'R-V5 (No silent omission of structural dimensions): Any structural dimension read in '
    'evidence[].note or listed in parameters[] (e.g. wall_thickness, fin_spacing, '
    'fin_thickness, base_thickness, rib_thickness, pocket_depth) MUST either be modeled in '
    'features[] using only the allowed feature types above, or be declared in a blocking '
    'open_question (blocking=true, status="open") whose question text starts with '
    '"unmodeled_structural_dimension:" and names the dimension. Do NOT invent a new feature '
    'type to satisfy this rule. NEVER downgrade such a dimension to a cosmetic detail or skip '
    'it in assumptions[]. A routine reading-confirmation question does not count as this '
    'declaration.'
)


# ---------------------------------------------------------------------------
# Inline fixture helpers
# ---------------------------------------------------------------------------
def _p(
    name: str,
    value: float,
    *,
    unit: str = "mm",
    mn: float | None = None,
    mx: float | None = None,
    criticality: str = "secondary",
    evidence_ref: str = "E1",
    description: str | None = None,
    confidence: float = 0.99,
) -> dict:
    v = float(value)
    lo = (v - 1.0) if mn is None else mn
    hi = (v + 1.0) if mx is None else mx
    return {
        "name": name,
        "value": v,
        "unit": unit,
        "min": lo,
        "max": hi,
        "description": description or f"{name} 尺寸",
        "source": "image_estimate",
        "confirmed": False,
        "criticality": criticality,
        "confidence": confidence,
        "evidence_ref": evidence_ref,
        "estimate_note": f"标注 {name}={value}",
    }


def _q(qid: str, target: str, text: str) -> dict:
    """Routine S15 high-confidence confirmation question (blocking/open, no reason)."""
    return {
        "id": qid,
        "target_kind": "parameter",
        "target_id": target,
        "question": text,
        "blocking": True,
        "status": "open",
    }


def _declare(
    spec: dict,
    target_id: str,
    *,
    qid: str = "Q90",
    question: str | None = None,
    blocking: bool = True,
    status: str = "open",
    target_kind: str = "parameter",
) -> dict:
    """Append an ``unmodeled_structural_dimension:`` declaration question."""
    s = copy.deepcopy(spec)
    s.setdefault("open_questions", []).append(
        {
            "id": qid,
            "target_kind": target_kind,
            "target_id": target_id,
            "question": question
            or f"unmodeled_structural_dimension: {target_id} 未在 features[] 中建模，请确认如何处理",
            "blocking": blocking,
            "status": status,
        }
    )
    return s


def _valid_plate(image_id: str = "sem-plate-01") -> dict:
    """Fully valid plate spec: all params referenced, check_vlm_output ok=True."""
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
            _p("length", 100, mn=99, mx=101, criticality="critical", description="总长"),
            _p("width", 60, mn=59, mx=61, criticality="critical", description="总宽"),
            _p("height", 8, mn=7.8, mx=8.2, criticality="critical", evidence_ref="E2", description="厚度"),
            _p("hole_diameter", 6, mn=5.8, mx=6.2, criticality="critical", description="孔径"),
            _p("corner_radius", 5, mn=4.8, mx=5.2, description="圆角半径"),
            _p("hole_inset", 10, mn=9.8, mx=10.2, criticality="critical", description="孔边距"),
        ],
        "constraints": [],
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
            {
                "id": "F2",
                "type": "corner_fillet",
                "params": {"radius": {"param": "corner_radius"}},
            },
            {
                "id": "F3",
                "type": "through_hole",
                "params": {"diameter": {"param": "hole_diameter"}},
                "positions": {"kind": "corners", "inset_param": "hole_inset"},
                "axis": "z",
            },
        ],
        "assumptions": [
            {
                "id": "A1",
                "text": "四个通孔关于板的中心对称分布。",
                "source": "ai_default",
                "affects": ["F3"],
            }
        ],
        "open_questions": [
            _q("Q1", "length", "请确认视觉读数 100 mm 是否准确"),
            _q("Q2", "width", "请确认视觉读数 60 mm 是否准确"),
            _q("Q3", "height", "请确认视觉读数 8 mm 是否准确"),
            _q("Q4", "hole_diameter", "请确认视觉读数 6 mm 是否准确"),
            _q("Q5", "hole_inset", "请确认视觉读数 10 mm 是否准确"),
        ],
    }


def _with_wall_thickness(spec: dict, value: float = 3.0) -> dict:
    s = copy.deepcopy(spec)
    s["parameters"].append(
        _p(
            "wall_thickness",
            value,
            mn=value - 0.5,
            mx=value + 0.5,
            evidence_ref="E2",
            description="外壳壁厚",
        )
    )
    return s


def _minimal_sem_spec(
    *,
    params: list[dict],
    features: list[dict],
    evidence: list[dict] | None = None,
    constraints: list[dict] | None = None,
    open_questions: list[dict] | None = None,
) -> dict:
    return {
        "schema_version": "2.0",
        "input_mode": "image",
        "part_type": "custom",
        "title": "语义测试零件",
        "summary": "语义门禁单测用最小 PartSpec v2 夹具。",
        "parameters": params,
        "features": features,
        "evidence": evidence
        if evidence is not None
        else [{"id": "E1", "image_id": "sem-01", "view_type": "top", "note": ""}],
        "constraints": constraints or [],
        "assumptions": [],
        "open_questions": open_questions or [],
    }


# ---------------------------------------------------------------------------
# 1. Correction 1 regression: routine S15 confirmation does NOT cover
# ---------------------------------------------------------------------------
def test_routine_s15_confirmation_does_not_cover_wall_thickness():
    spec = _valid_plate()
    spec["open_questions"].append(
        _q("Q6", "wall_thickness", "请确认视觉读数 3 mm 是否准确")  # routine confirmation
    )
    # wall_thickness must exist as target for the S15 question; add it unreferenced.
    spec = _with_wall_thickness(spec)
    # Its Q6 question is a routine confirmation (does NOT start with the prefix).
    rep = check_vlm_semantics(spec)
    assert rep.ok is False
    assert rep.blocking_count == 1
    locs = [(f.code, f.severity, f.location) for f in rep.findings]
    assert ("unreferenced_structural_param", "blocking", "parameters[wall_thickness]") in locs


# ---------------------------------------------------------------------------
# 2. unmodeled_structural_dimension: blocking+open DOES cover structural params
# ---------------------------------------------------------------------------
def test_unmodeled_structural_dimension_declarations_cover_structural_params():
    base = _minimal_sem_spec(
        params=[
            _p("length", 60),
            _p("width", 60),
            _p("height", 20),
            _p("base_thickness", 5),
            _p("fin_thickness", 2),
            _p("fin_pitch", 12),
        ],
        features=[
            {
                "id": "F1",
                "type": "box",
                "params": {
                    "length": {"param": "length"},
                    "width": {"param": "width"},
                    "height": {"param": "height"},
                },
            }
        ],
        evidence=[{"id": "E1", "image_id": "sem-09", "view_type": "top", "note": "60x60 散热片"}],
    )
    # Undeclared → all three structural params are blocking.
    before = check_vlm_semantics(base)
    assert before.ok is False
    assert before.blocking_count == 3
    flagged = {f.location for f in before.findings if f.severity == "blocking"}
    assert flagged == {
        "parameters[base_thickness]",
        "parameters[fin_thickness]",
        "parameters[fin_pitch]",
    }

    # Declared (blocking=True, status="open", question starts with prefix) → covered.
    declared = copy.deepcopy(base)
    declared["open_questions"] = [
        {
            "id": "Q7",
            "target_kind": "parameter",
            "target_id": "fin_thickness",
            "question": "unmodeled_structural_dimension: fin_thickness",
            "blocking": True,
            "status": "open",
        },
        {
            "id": "Q8",
            "target_kind": "parameter",
            "target_id": "fin_pitch",
            "question": "unmodeled_structural_dimension: fin_pitch",
            "blocking": True,
            "status": "open",
        },
        {
            "id": "Q9",
            "target_kind": "parameter",
            "target_id": "base_thickness",
            "question": "unmodeled_structural_dimension: base_thickness",
            "blocking": True,
            "status": "open",
        },
    ]
    after = check_vlm_semantics(declared)
    assert after.ok is True
    assert after.blocking_count == 0
    assert after.warning_count == 0
    assert after.findings == ()

    # Also covered when the question text names the param but target_id differs.
    by_text = _minimal_sem_spec(
        params=[_p("wall_thickness", 3), _p("length", 10)],
        features=[
            {"id": "F1", "type": "box", "params": {"length": {"param": "length"}}}
        ],
        evidence=[{"id": "E1", "image_id": "sem-01", "view_type": "top", "note": ""}],
        open_questions=[
            {
                "id": "Q1",
                "target_kind": "parameter",
                "target_id": "length",
                "question": "unmodeled_structural_dimension: wall_thickness is not modeled",
                "blocking": True,
                "status": "open",
            }
        ],
    )
    rep_text = check_vlm_semantics(by_text)
    assert rep_text.ok is True
    assert rep_text.blocking_count == 0


@pytest.mark.parametrize(
    "blocking,status",
    [(False, "open"), (True, "resolved"), (False, "resolved")],
)
def test_declaration_requires_blocking_true_and_status_open(blocking, status):
    spec = _minimal_sem_spec(
        params=[_p("wall_thickness", 3), _p("length", 10)],
        features=[{"id": "F1", "type": "box", "params": {"length": {"param": "length"}}}],
        evidence=[{"id": "E1", "image_id": "sem-01", "view_type": "top", "note": ""}],
        open_questions=[
            {
                "id": "Q1",
                "target_kind": "parameter",
                "target_id": "wall_thickness",
                "question": "unmodeled_structural_dimension: wall_thickness",
                "blocking": blocking,
                "status": status,
            }
        ],
    )
    rep = check_vlm_semantics(spec)
    assert rep.ok is False
    assert rep.blocking_count == 1
    assert rep.findings[0].location == "parameters[wall_thickness]"


def test_declaration_without_prefix_does_not_cover():
    spec = _minimal_sem_spec(
        params=[_p("wall_thickness", 3), _p("length", 10)],
        features=[{"id": "F1", "type": "box", "params": {"length": {"param": "length"}}}],
        evidence=[{"id": "E1", "image_id": "sem-01", "view_type": "top", "note": ""}],
        open_questions=[
            {
                "id": "Q1",
                "target_kind": "parameter",
                "target_id": "wall_thickness",
                "question": "请确认壁厚 wall_thickness 是否准确",  # no prefix
                "blocking": True,
                "status": "open",
            }
        ],
    )
    rep = check_vlm_semantics(spec)
    assert rep.ok is False
    assert rep.blocking_count == 1


# ---------------------------------------------------------------------------
# 3. positions references: hole_inset / pcd / start_angle are NOT flagged
# ---------------------------------------------------------------------------
def test_positions_references_inset_param_pcd_and_start_angle_not_flagged():
    plate = _minimal_sem_spec(
        params=[
            _p("length", 100),
            _p("width", 60),
            _p("height", 8),
            _p("hole_diameter", 6),
            _p("hole_inset", 10),
        ],
        features=[
            {
                "id": "F1",
                "type": "box",
                "params": {
                    "length": {"param": "length"},
                    "width": {"param": "width"},
                    "height": {"param": "height"},
                },
            },
            {
                "id": "F2",
                "type": "through_hole",
                "params": {"diameter": {"param": "hole_diameter"}},
                "positions": {"kind": "corners", "inset_param": "hole_inset"},
            },
        ],
        evidence=[{"id": "E1", "image_id": "sem-p", "view_type": "top", "note": ""}],
    )
    rep_plate = check_vlm_semantics(plate)
    assert "hole_inset" in rep_plate.referenced_params
    assert rep_plate.ok is True and rep_plate.blocking_count == 0 and rep_plate.warning_count == 0

    flange = _minimal_sem_spec(
        params=[
            _p("outer_diameter", 120),
            _p("inner_diameter", 40),
            _p("height", 12),
            _p("pcd", 90),
            _p("bolt_hole_diameter", 10),
            _p("start_angle", 0, unit="deg", mn=-360, mx=360),
        ],
        features=[
            {
                "id": "F1",
                "type": "tube",
                "params": {
                    "outer_diameter": {"param": "outer_diameter"},
                    "inner_diameter": {"param": "inner_diameter"},
                    "height": {"param": "height"},
                },
            },
            {
                "id": "F2",
                "type": "through_hole",
                "params": {"diameter": {"param": "bolt_hole_diameter"}},
                "positions": {
                    "kind": "polar_array",
                    "count": 6,
                    "pcd_param": "pcd",
                    "start_angle_param": "start_angle",
                },
            },
        ],
        evidence=[{"id": "E1", "image_id": "sem-f", "view_type": "top", "note": ""}],
    )
    rep_flange = check_vlm_semantics(flange)
    assert {"pcd", "start_angle"} <= set(rep_flange.referenced_params)
    assert rep_flange.ok is True and rep_flange.findings == ()


def test_constraints_param_reference_counts_as_referenced():
    spec = _minimal_sem_spec(
        params=[_p("length", 10), _p("wall_thickness", 3)],
        features=[{"id": "F1", "type": "box", "params": {"length": {"param": "length"}}}],
        constraints=[
            {
                "id": "c1",
                "kind": "min_wall",
                "value": 3,
                "unit": "mm",
                "target_param": "wall_thickness",
            }
        ],
        evidence=[{"id": "E1", "image_id": "sem-c", "view_type": "top", "note": ""}],
    )
    rep = check_vlm_semantics(spec)
    assert "wall_thickness" in rep.referenced_params
    assert rep.ok is True and rep.blocking_count == 0


# ---------------------------------------------------------------------------
# 4. total_length unreferenced → warning only, ok=True
# ---------------------------------------------------------------------------
def test_total_length_unreferenced_is_warning_only_and_ok_true():
    spec = _minimal_sem_spec(
        params=[
            _p("total_length", 100),
            _p("middle_length", 60),
            _p("end_length", 20),
            _p("middle_diameter", 20),
            _p("end_diameter", 12),
        ],
        features=[
            {
                "id": "F1",
                "type": "cylinder",
                "params": {
                    "diameter": {"param": "middle_diameter"},
                    "height": {"param": "middle_length"},
                },
            },
            {
                "id": "F2",
                "type": "cylinder",
                "params": {
                    "diameter": {"param": "end_diameter"},
                    "height": {"param": "end_length"},
                },
            },
        ],
        evidence=[
            {
                "id": "E1",
                "image_id": "sem-shaft",
                "view_type": "front",
                "note": "Front view showing stepped shaft with dimensions 100, 60, 20, Ø20, and 2xØ12",
            }
        ],
    )
    rep = check_vlm_semantics(spec)
    assert rep.ok is True
    assert rep.blocking_count == 0
    assert rep.warning_count == 1
    assert len(rep.findings) == 1
    f = rep.findings[0]
    assert isinstance(f, VLMSemanticFinding)
    assert f.code == "unreferenced_structural_param"
    assert f.severity == "warning"
    assert f.location == "parameters[total_length]"


# ---------------------------------------------------------------------------
# 5. evidence note "片间距 12, 片厚 2" missing → blocking
# ---------------------------------------------------------------------------
def test_evidence_note_readings_missing_from_parameters_are_blocking():
    spec = _minimal_sem_spec(
        params=[
            _p("length", 60),
            _p("width", 60),
            _p("height", 20),
            _p("base_thickness", 5),
        ],
        features=[
            {
                "id": "F1",
                "type": "box",
                "params": {
                    "length": {"param": "length"},
                    "width": {"param": "width"},
                    "height": {"param": "height"},
                },
            }
        ],
        evidence=[
            {
                "id": "E1",
                "image_id": "sem-09",
                "view_type": "top",
                "note": "片间距 12, 片厚 2",
            }
        ],
    )
    rep = check_vlm_semantics(spec)
    assert rep.ok is False
    ev_findings = [f for f in rep.findings if f.code == "evidence_dimension_missing_param"]
    assert len(ev_findings) == 2
    assert all(f.severity == "blocking" for f in ev_findings)
    assert all(f.location == "evidence[E1].note" for f in ev_findings)
    assert rep.blocking_count == len([f for f in rep.findings if f.severity == "blocking"])


def test_evidence_symbol_or_mm_reading_missing_is_warning_and_declared_is_covered():
    spec = _minimal_sem_spec(
        params=[_p("length", 50), _p("width", 30)],
        features=[
            {
                "id": "F1",
                "type": "box",
                "params": {
                    "length": {"param": "length"},
                    "width": {"param": "width"},
                },
            }
        ],
        evidence=[
            {"id": "E1", "image_id": "sem-w", "view_type": "top", "note": "Ø9 与 14 mm 标注"}
        ],
    )
    rep = check_vlm_semantics(spec)
    assert rep.ok is True  # plain numeric readings → warnings only
    assert rep.blocking_count == 0
    assert rep.warning_count == 2
    assert {f.severity for f in rep.findings} == {"warning"}
    assert {f.code for f in rep.findings} == {"evidence_dimension_missing_param"}

    # A declaration question naming the numeric value or keyword covers it.
    declared = copy.deepcopy(spec)
    declared["open_questions"] = [
        {
            "id": "Q1",
            "target_kind": "assumption",
            "target_id": "A1",
            "question": "unmodeled_structural_dimension: Ø9 和 14 mm 读数未建模",
            "blocking": True,
            "status": "open",
        }
    ]
    rep_decl = check_vlm_semantics(declared)
    assert rep_decl.ok is True
    assert rep_decl.warning_count == 0


# ---------------------------------------------------------------------------
# 6. Documented Check B numeric-coincidence limitation
# ---------------------------------------------------------------------------
def test_check_b_numeric_coincidence_known_limitation():
    """KNOWN LIMITATION (documented in check_vlm_semantics docstring):

    Check B matches readings against ``parameters[].value`` by NUMERIC VALUE ONLY.
    If an unrelated parameter happens to have the same number, a missing reading
    is accidentally accepted (false negative). Here the note reads "片间距 12"
    but the only parameter with value 12 is the unrelated ``length``.
    """
    coincident = _minimal_sem_spec(
        params=[_p("length", 12), _p("width", 60)],
        features=[
            {
                "id": "F1",
                "type": "box",
                "params": {"length": {"param": "length"}, "width": {"param": "width"}},
            }
        ],
        evidence=[
            {"id": "E1", "image_id": "sem-09", "view_type": "top", "note": "片间距 12"}
        ],
    )
    rep = check_vlm_semantics(coincident)
    # Limitation: numeric value 12 coincides with length=12 → NOT flagged.
    assert rep.ok is True
    assert rep.blocking_count == 0
    assert rep.findings == ()

    # The same reading IS flagged as blocking once no parameter has value 12.
    not_coincident = copy.deepcopy(coincident)
    not_coincident["parameters"][0]["value"] = 60
    rep2 = check_vlm_semantics(not_coincident)
    assert rep2.ok is False
    assert rep2.blocking_count == 1
    assert rep2.findings[0].code == "evidence_dimension_missing_param"
    assert rep2.findings[0].severity == "blocking"


# ---------------------------------------------------------------------------
# Report / finding dataclass invariants
# ---------------------------------------------------------------------------
def test_report_and_finding_are_frozen_and_ok_derived_from_blocking_count():
    rep = check_vlm_semantics(_valid_plate())
    assert isinstance(rep, VLMSemanticReport)
    assert rep.ok is True and rep.ok == (rep.blocking_count == 0)
    assert rep.blocking_count == 0 and rep.warning_count == 0
    assert isinstance(rep.findings, tuple)
    assert isinstance(rep.referenced_params, tuple)
    assert "hole_inset" in rep.referenced_params
    with pytest.raises(FrozenInstanceError):
        rep.ok = False  # type: ignore[misc]

    bad = check_vlm_semantics(_with_wall_thickness(_valid_plate()))
    assert bad.ok is False and bad.ok == (bad.blocking_count == 0)
    assert isinstance(bad.findings[0], VLMSemanticFinding)
    with pytest.raises(FrozenInstanceError):
        bad.findings[0].severity = "warning"  # type: ignore[misc]

    # to_dict is JSON-serializable.
    payload = json.dumps({"report": bad.to_dict()}, ensure_ascii=False)
    parsed = json.loads(payload)
    assert parsed["report"]["blocking_count"] == 1
    assert parsed["report"]["ok"] is False


# ---------------------------------------------------------------------------
# 7. Single-budget merged repair (Correction 3)
# ---------------------------------------------------------------------------
def test_build_repair_messages_carries_semantic_findings_verbatim_and_v2v4_system():
    line = "[blocking] unreferenced_structural_param @ parameters[wall_thickness]: test detail"
    payload = build_vlm_repair_messages(
        "RAW_PREV",
        ["cv-1"],
        ["err-1"],
        image_id="sem-01",
        semantic_findings=[line],
        system_instruction=VLM_SYSTEM_INSTRUCTION_V2_V4,
    )
    assert payload["system"] == VLM_SYSTEM_INSTRUCTION_V2_V4
    assert payload["messages"][0] == {
        "role": "system",
        "content": VLM_SYSTEM_INSTRUCTION_V2_V4,
    }
    assert payload["semantic_findings"] == [line]
    user = payload["messages"][1]["content"]
    assert line in user  # verbatim
    assert "RAW_PREV" in user and "cv-1" in user and "err-1" in user
    assert "unmodeled_structural_dimension:" in user
    assert len(payload["constraints"]) == 3


def test_merged_repair_budget_strictly_one_structural_and_semantic_in_round2():
    # Round 1: structural error (out-of-enum view_type "side") + semantic blocking
    # (wall_thickness unreferenced, only routine S15 Q6 → not coverage).
    round1 = _with_wall_thickness(_valid_plate("sem-merged"))
    round1["evidence"][1]["view_type"] = "side"
    round1["open_questions"].append(
        _q("Q6", "wall_thickness", "请确认视觉读数 3 mm 是否准确")
    )
    c1 = check_vlm_output(round1, expected_image_ids=["sem-merged"])
    assert c1.ok is False and c1.errors and c1.contract_violations == []
    s1 = check_vlm_semantics(round1)
    assert s1.ok is False and s1.blocking_count == 1

    # Round 2 fixes BOTH: view_type back to "front" + unmodeled declaration.
    round2 = _with_wall_thickness(_valid_plate("sem-merged"))
    round2["open_questions"].append(
        _q("Q6", "wall_thickness", "请确认视觉读数 3 mm 是否准确")
    )
    round2 = _declare(round2, "wall_thickness", qid="Q7")
    c2 = check_vlm_output(round2, expected_image_ids=["sem-merged"])
    assert c2.ok is True and c2.errors == [] and c2.contract_violations == []
    s2 = check_vlm_semantics(round2)
    assert s2.ok is True and s2.blocking_count == 0

    calls: list[dict] = []
    outputs = [json.dumps(round1, ensure_ascii=False), json.dumps(round2, ensure_ascii=False)]

    def fake_call_vlm(**kwargs):
        calls.append(dict(kwargs))
        return outputs[kwargs["round_index"] - 1]

    result = run_vlm_with_one_repair(
        fake_call_vlm,
        image_id="sem-merged",
        max_repairs=1,
        system_instruction=VLM_SYSTEM_INSTRUCTION_V2_V4,
        prompt_version=VLM_PROMPT_VERSION_V2_V4,
    )
    # Strictly one repair call in total; Round 1 + Round 2 = 2 calls, no Round 3.
    assert [c["round_index"] for c in calls] == [1, 2]
    assert result.call_count == 2
    assert result.repair_rounds == 1
    assert result.repair_call_count == 1
    assert len(result.attempts) == 2
    assert result.repaired_ok is True
    assert result.valid_clean is True

    # Both structural error and semantic blocking finding were merged into the
    # SAME Round 2 repair message (verbatim), under the v2-v4 system prompt.
    repair_msg = calls[1]
    assert repair_msg["system"] == VLM_SYSTEM_INSTRUCTION_V2_V4
    assert repair_msg["messages"][0]["content"] == VLM_SYSTEM_INSTRUCTION_V2_V4
    user = repair_msg["messages"][1]["content"]
    assert "side" in user  # structural error carried
    assert "view_type" in user or "enum" in user
    assert "unreferenced_structural_param" in user  # semantic finding carried
    assert "wall_thickness" in user
    assert repair_msg["semantic_findings"] == [
        result.attempts[0].semantic_report.findings[0].to_repair_line()
    ]
    assert len(repair_msg["constraints"]) == 3

    # Both rounds' semantic reports are preserved in attempts.
    assert result.attempts[0].semantic_report is not None
    assert result.attempts[0].semantic_report.blocking_count == 1
    assert result.attempts[1].semantic_report is not None
    assert result.attempts[1].semantic_report.ok is True
    assert result.final_semantic_report is result.attempts[1].semantic_report
    d = result.to_dict()
    assert d["final_semantic_report"]["ok"] is True
    assert d["attempts"][0]["semantic_report"]["blocking_count"] == 1


def test_semantic_blocking_only_round1_triggers_one_repair_and_clean_pass():
    round1 = _with_wall_thickness(_valid_plate("sem-only"))
    round1["open_questions"].append(
        _q("Q6", "wall_thickness", "请确认视觉读数 3 mm 是否准确")
    )
    c1 = check_vlm_output(round1, expected_image_ids=["sem-only"])
    assert c1.ok is True and c1.errors == [] and c1.contract_violations == []
    assert check_vlm_semantics(round1).ok is False

    round2 = _declare(round1, "wall_thickness", qid="Q7")
    round_indices: list[int] = []

    def fake_call_vlm(**kwargs):
        round_indices.append(kwargs["round_index"])
        return json.dumps(
            round1 if kwargs["round_index"] == 1 else round2, ensure_ascii=False
        )

    result = run_vlm_with_one_repair(fake_call_vlm, image_id="sem-only", max_repairs=1)
    assert round_indices == [1, 2]
    assert result.repair_rounds == 1
    assert result.repaired_ok is True
    assert result.valid_clean is True
    assert result.final_semantic_report.ok is True


def test_newly_appearing_semantic_blocking_after_round2_fails_closed_no_round3():
    # Round 1: structural error only (semantics clean).
    round1 = _valid_plate("sem-new")
    round1["evidence"][1]["view_type"] = "side"
    c1 = check_vlm_output(round1, expected_image_ids=["sem-new"])
    s1 = check_vlm_semantics(round1)
    assert c1.ok is False and c1.errors
    assert s1.ok is True and s1.blocking_count == 0

    # Round 2: structural error fixed, BUT a new semantic blocking appears
    # (wall_thickness unreferenced, only a routine confirmation question).
    round2 = _with_wall_thickness(_valid_plate("sem-new"))
    round2["open_questions"].append(
        _q("Q6", "wall_thickness", "请确认视觉读数 3 mm 是否准确")
    )
    c2 = check_vlm_output(round2, expected_image_ids=["sem-new"])
    assert c2.ok is True and c2.errors == [] and c2.contract_violations == []
    assert check_vlm_semantics(round2).ok is False

    round_indices: list[int] = []
    outputs = [json.dumps(round1, ensure_ascii=False), json.dumps(round2, ensure_ascii=False)]

    def fake_call_vlm(**kwargs):
        round_indices.append(kwargs["round_index"])
        return outputs[kwargs["round_index"] - 1]

    result = run_vlm_with_one_repair(fake_call_vlm, image_id="sem-new", max_repairs=1)
    assert round_indices == [1, 2]  # strictly no Round 3
    assert result.call_count == 2
    assert result.repair_rounds == 1
    assert result.repaired_ok is False
    assert result.valid_clean is False
    assert len(result.attempts) == 2
    assert result.final_semantic_report is not None
    assert result.final_semantic_report.ok is False
    assert result.final_semantic_report.blocking_count == 1
    assert result.final_check.errors == [] and result.final_check.contract_violations == []

    # drawing_intake wiring: fail-closed via safe_gate, never enters build.
    adapter = DrawingIntakeAdapter()
    intake = adapter.extract(
        _DUMMY_PNG,
        mode="mock",
        mock_prediction=round1,
        repair_raw_prediction=round2,
    )
    res = run_drawing_pipeline(intake, build=False)
    assert res["repair_rounds"] == 1
    assert res["repaired_ok"] is False
    assert res["repair"]["call_count"] == 2
    assert res["repair"]["repair_call_count"] == 1
    assert len(res["repair"]["attempts"]) == 2
    assert res["repair"]["final_semantic_report"]["ok"] is False
    assert res["repair"]["final_semantic_report"]["blocking_count"] == 1
    assert res["status"] == "safe_gate_blocked"
    assert res["ready"] is False
    assert res["safe_gate"]["triggered"] is True
    assert res["safe_gate"]["blocks_codegen"] is True
    assert res["stages"]["safe_gate"] == "blocked"
    assert res["stages"]["build123d_sandbox"] == "not_run"
    assert res["spec_v1"] is None and res["build"] is None and res["stl_base64"] is None


def test_clean_round1_with_warning_only_semantics_does_not_repair():
    # total_length warning only → semantic ok=True → 0 repairs.
    shaft = _minimal_sem_spec(
        params=[
            _p("total_length", 100),
            _p("middle_length", 60),
            _p("end_length", 20),
            _p("middle_diameter", 20),
            _p("end_diameter", 12),
        ],
        features=[
            {
                "id": "F1",
                "type": "cylinder",
                "params": {
                    "diameter": {"param": "middle_diameter"},
                    "height": {"param": "middle_length"},
                },
            },
            {
                "id": "F2",
                "type": "cylinder",
                "params": {
                    "diameter": {"param": "end_diameter"},
                    "height": {"param": "end_length"},
                },
            },
        ],
        evidence=[
            {
                "id": "E1",
                "image_id": "sem-shaft",
                "view_type": "front",
                "note": "Front view showing stepped shaft with dimensions 100, 60, 20, Ø20, and 2xØ12",
            }
        ],
    )
    rep = check_vlm_semantics(shaft)
    assert rep.ok is True and rep.warning_count == 1

    # Make it a valid v2 output contract (descriptions/confidence fields exist via _p;
    # add S15 confirmation questions for critical items is unnecessary: all are secondary).
    calls: list[int] = []

    def fake_call_vlm(**kwargs):
        calls.append(kwargs["round_index"])
        return json.dumps(shaft, ensure_ascii=False)

    result = run_vlm_with_one_repair(fake_call_vlm, image_id="sem-shaft", max_repairs=1)
    # If check_vlm_output rejects the minimal fixture structurally, it would repair;
    # this fixture is contract-complete enough (parameters+features+evidence) that
    # the only non-structural issue is the warning-level semantic finding.
    if result.attempts[0].check.ok and not result.attempts[0].check.errors:
        assert calls == [1]
        assert result.repair_rounds == 0
        assert result.attempts[0].semantic_report.warning_count == 1
    else:  # pragma: no cover - defensive: fixture contract issue would be a test bug
        raise AssertionError(result.attempts[0].check.errors)


# ---------------------------------------------------------------------------
# 8. v2-v4 prompt constant: preserves v2-v3 content + exact R-V5 wording
# ---------------------------------------------------------------------------
def test_v2_v4_prompt_preserves_v2_v3_content_and_exact_r_v5_paragraph():
    assert VLM_PROMPT_VERSION_V2_V4 == "vlm-part-spec-v2-v4"
    v3 = VLM_SYSTEM_INSTRUCTION_V2_V3
    v4 = VLM_SYSTEM_INSTRUCTION_V2_V4
    # v2-v3 constant must remain byte-identical to its approved hash.
    assert hashlib.sha256(v3.encode("utf-8")).hexdigest() == (
        "3921c3a43aebf38a82ae8f2bfaa0ebf05718467e2483b68f245386e1898b9059"
    )
    # v2-v4 header says v2-v4; all v2-v3 body content is preserved.
    assert "vlm-part-spec-v2-v4" in v4
    assert "vlm-part-spec-v2-v3" not in v4
    restored = v4.replace(_EXPECTED_R_V5 + "\n\n", "").replace(
        "vlm-part-spec-v2-v4", "vlm-part-spec-v2-v3", 1
    )
    assert restored == v3

    # Exact verbatim R-V5 paragraph, inserted immediately before 只返回一个合法 JSON.
    assert _EXPECTED_R_V5 in v4
    assert v4.count("R-V5 (No silent omission of structural dimensions):") == 1
    r_idx = v4.index(_EXPECTED_R_V5)
    tail_idx = v4.index("只返回一个合法 JSON")
    assert r_idx < tail_idx
    assert v4[tail_idx:].startswith("只返回一个合法 JSON 对象，不要任何多余文字。")
    assert v4[r_idx + len(_EXPECTED_R_V5) : tail_idx].strip() == ""
    assert len(v4.encode("utf-8")) == len(v3.encode("utf-8")) + len(_EXPECTED_R_V5.encode("utf-8")) + 2
