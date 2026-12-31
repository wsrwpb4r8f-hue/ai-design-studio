"""Wave 1 Track 1: D (axis-aware validator fixes) + B1 (clarification consistency).

Deterministic unit tests, 0 real LLM / VLM calls (mock transport only).

D  — validator axis-awareness:
     1. ``ais/checks/analytic.py``: through_hole / counterbored_hole /
        through_slot cut length follows the feature ``axis`` on a single box
        base ({"x": L, "y": W, "z": H}); cross-axis holes on a cylinder/tube
        and multi-body specs still return ``None`` (C2 sanity fallback).
     2. ``ais/spec/semantic.py``: ``explicit_xy`` bounds use the plane
        perpendicular to the axis: z -> (L, W), y -> (L, Z_extent),
        x -> (W, Z_extent).

B1 — clarification consistency (no false blocking):
     3. ``ais/spec/semantic.py``: a blocking/open open_question whose target
        parameter is already source=user + confirmed=true is downgraded to the
        warning ``OPEN_QUESTION_ON_CONFIRMED_PARAM`` (never blocking); an
        unconfirmed critical ai_default still blocks through S10.
     4. ``ais/pipeline/agent.py::_handle_clarify_payload``: when the spec
        passes structural + semantic validation with blocks_codegen=false,
        clarify questions pointing at already-confirmed user parameters are
        filtered out with a warning trace; if no blocking question remains the
        orchestrator goes straight to SPEC_READY / CodeGen, never CLARIFYING.
"""

from __future__ import annotations

import copy
import json

import pytest
from conftest import load_script, load_spec

from ais.checks.analytic import analytic_volume
from ais.pipeline import SingleAgentOrchestrator
from ais.spec import ensure_codegen_ready, validate_spec
from ais.storage import ProjectStore

P01_SPEC = load_spec("P01")
P01_SCRIPT = load_script("P01")
P02_SPEC = load_spec("P02")


# ===========================================================================
# D-1: analytic_volume axis-aware cut length (single box base)
# ===========================================================================
def _box_base(length=60.0, width=40.0, height=12.0):
    return {
        "id": "F1",
        "type": "box",
        "params": {
            "length": {"literal": length},
            "width": {"literal": width},
            "height": {"literal": height},
        },
    }


def _hole_feature(ftype="through_hole", axis=None, **params):
    feat = {
        "id": "F2",
        "type": ftype,
        "params": params,
        "positions": {
            "kind": "explicit_xy",
            "points": [{"x": {"literal": 30}, "y": {"literal": 20}}],
        },
    }
    if axis is not None:
        feat["axis"] = axis
    return feat


def _spec_with(features, part_type="custom", parameters=None):
    return {
        "part_type": part_type,
        "parameters": parameters or [],
        "features": features,
    }


def test_analytic_box_through_hole_default_axis_z_uses_height():
    spec = _spec_with([_box_base(), _hole_feature("through_hole", diameter={"literal": 4})])
    expected = 60 * 40 * 12 - 3.141592653589793 * 4 * 12
    assert analytic_volume(spec) == pytest.approx(expected, rel=1e-12)


def test_analytic_box_through_hole_axis_y_uses_width():
    spec = _spec_with([_box_base(), _hole_feature("through_hole", axis="y", diameter={"literal": 4})])
    expected = 60 * 40 * 12 - 3.141592653589793 * 4 * 40  # width 40, NOT height 12
    assert analytic_volume(spec) == pytest.approx(expected, rel=1e-12)


def test_analytic_box_through_hole_axis_x_uses_length():
    spec = _spec_with([_box_base(), _hole_feature("through_hole", axis="x", diameter={"literal": 4})])
    expected = 60 * 40 * 12 - 3.141592653589793 * 4 * 60  # length 60, NOT height 12
    assert analytic_volume(spec) == pytest.approx(expected, rel=1e-12)


def test_analytic_box_counterbored_hole_axis_y_uses_width():
    feat = _hole_feature(
        "counterbored_hole",
        axis="y",
        diameter={"literal": 5},
        counterbore_diameter={"literal": 9},
        counterbore_depth={"literal": 3},
    )
    spec = _spec_with([_box_base(), feat])
    import math

    expected = 60 * 40 * 12 - (math.pi * 2.5**2 * (40 - 3) + math.pi * 4.5**2 * 3)
    assert analytic_volume(spec) == pytest.approx(expected, rel=1e-12)
    # default z-axis still cuts the height (12)
    feat_z = copy.deepcopy(feat)
    feat_z.pop("axis")
    spec_z = _spec_with([_box_base(), feat_z])
    expected_z = 60 * 40 * 12 - (math.pi * 2.5**2 * (12 - 3) + math.pi * 4.5**2 * 3)
    assert analytic_volume(spec_z) == pytest.approx(expected_z, rel=1e-12)


def test_analytic_box_through_slot_axis_x_and_y_use_matching_extent():
    slot_x = _hole_feature("through_slot", axis="x", length={"literal": 10}, width={"literal": 5})
    assert analytic_volume(_spec_with([_box_base(), slot_x])) == pytest.approx(60 * 40 * 12 - 50 * 60, rel=1e-12)
    slot_y = _hole_feature("through_slot", axis="y", length={"literal": 10}, width={"literal": 5})
    assert analytic_volume(_spec_with([_box_base(), slot_y])) == pytest.approx(60 * 40 * 12 - 50 * 40, rel=1e-12)
    slot_z = _hole_feature("through_slot", length={"literal": 10}, width={"literal": 5})
    assert analytic_volume(_spec_with([_box_base(), slot_z])) == pytest.approx(60 * 40 * 12 - 50 * 12, rel=1e-12)


def test_analytic_cylinder_same_axis_ok_cross_axis_falls_back_to_none():
    cyl = {
        "id": "F1",
        "type": "cylinder",
        "axis": "z",
        "params": {"diameter": {"literal": 20}, "height": {"literal": 30}},
    }
    same = _spec_with([cyl, _hole_feature("through_hole", axis="z", diameter={"literal": 4})], part_type="flange")
    import math

    assert analytic_volume(same) == pytest.approx(math.pi * 10**2 * 30 - math.pi * 2**2 * 30, rel=1e-12)
    for axis in ("x", "y"):
        cross = _spec_with([cyl, _hole_feature("through_hole", axis=axis, diameter={"literal": 4})], part_type="flange")
        assert analytic_volume(cross) is None


def test_analytic_tube_cross_axis_and_multibody_return_none():
    tube = {
        "id": "F1",
        "type": "tube",
        "axis": "z",
        "params": {
            "outer_diameter": {"literal": 20},
            "inner_diameter": {"literal": 10},
            "height": {"literal": 30},
        },
    }
    cross = _spec_with([tube, _hole_feature("through_hole", axis="x", diameter={"literal": 4})], part_type="flange")
    assert analytic_volume(cross) is None
    multi = _spec_with([_box_base(), copy.deepcopy(_box_base())])
    multi["features"][1]["id"] = "F2"
    assert analytic_volume(multi) is None


def test_analytic_matches_synthetic_s3_exact_volume_and_rejects_naive_height_formula():
    import math
    from pathlib import Path

    syn = Path(__file__).resolve().parents[1] / "synthetic"
    spec = json.loads((syn / "S3.json").read_text(encoding="utf-8"))
    p = {x["name"]: float(x["value"]) for x in spec["parameters"]}
    exact = (
        p["length"] * p["width"] * p["height"]
        - 2
        * (
            math.pi * (p["hole_d"] / 2) ** 2 * (p["height"] - p["cb_depth"])
            + math.pi * (p["cb_d"] / 2) ** 2 * p["cb_depth"]
        )
        - math.pi * (p["side_hole_d"] / 2) ** 2 * p["width"]
    )
    assert analytic_volume(spec) == pytest.approx(exact, rel=1e-12)
    naive_height = exact + math.pi * (p["side_hole_d"] / 2) ** 2 * (p["width"] - p["height"])
    assert abs(analytic_volume(spec) - naive_height) / naive_height > 0.005  # old bug was outside the C2 0.5% gate


# ===========================================================================
# D-2: semantic explicit_xy bounds are axis-aware
# ===========================================================================
def _sem_spec(length, width, height, hole_axis, px, py, hole_d=4):
    """Single box base + one explicit_xy through hole (literal coordinates)."""
    return {
        "schema_version": "1.0",
        "part_type": "custom",
        "title": "axis bound test",
        "summary": "axis bound test",
        "parameters": [
            {"name": "length", "value": length, "unit": "mm", "min": 10, "max": 500, "description": "L", "source": "user", "confirmed": True, "criticality": "critical"},
            {"name": "width", "value": width, "unit": "mm", "min": 10, "max": 500, "description": "W", "source": "user", "confirmed": True, "criticality": "critical"},
            {"name": "height", "value": height, "unit": "mm", "min": 1, "max": 200, "description": "H", "source": "user", "confirmed": True, "criticality": "critical"},
        ],
        "constraints": [
            {"id": "min_wall", "kind": "min_wall", "value": 1.0, "unit": "mm", "source": "ai_default", "confirmed": False}
        ],
        "features": [
            {
                "id": "F1",
                "type": "box",
                "params": {"length": {"param": "length"}, "width": {"param": "width"}, "height": {"param": "height"}},
            },
            {
                "id": "F2",
                "type": "through_hole",
                "axis": hole_axis,
                "params": {"diameter": {"literal": hole_d}},
                "positions": {"kind": "explicit_xy", "points": [{"x": {"literal": px}, "y": {"literal": py}}]},
            },
        ],
        "assumptions": [
            {"id": "A1", "text": "min_wall default", "source": "ai_default", "affects": ["min_wall"]}
        ],
        "open_questions": [],
    }


def _sem_codes(spec):
    structural, sem = validate_spec(spec)
    assert structural == [], structural[:2]
    return sem.error_codes(), sem.warning_codes(), sem.blocks_codegen


def test_explicit_xy_axis_x_uses_width_and_z_extent_not_length():
    # box 40 (L) x 80 (W) x 10 (H); axis=x plane is (y,z) -> (W, Z_extent).
    # y=70 is valid against W=80 even though it exceeds L=40 (old bug flagged it).
    errs, _, _ = _sem_codes(_sem_spec(40, 80, 10, "x", 70, 5))
    assert "HOLE_OUT_OF_BOUNDS" not in errs
    # z=20 exceeds Z_extent=10 -> must be rejected (old code compared it to W=80 and missed it).
    errs2, _, _ = _sem_codes(_sem_spec(40, 80, 10, "x", 30, 20))
    assert "HOLE_OUT_OF_BOUNDS" in errs2
    # y near the width edge: 78 + d/2(=2) = 80 == W -> allowed; 79 + 2 = 81 > W -> rejected
    errs3, _, _ = _sem_codes(_sem_spec(40, 80, 10, "x", 78, 5))
    assert "HOLE_OUT_OF_BOUNDS" not in errs3
    errs4, _, _ = _sem_codes(_sem_spec(40, 80, 10, "x", 79, 5))
    assert "HOLE_OUT_OF_BOUNDS" in errs4


def test_explicit_xy_axis_y_uses_length_and_z_extent():
    # box 40 x 80 x 10; axis=y plane is (x,z) -> (L=40, Z_extent=10)
    errs, _, _ = _sem_codes(_sem_spec(40, 80, 10, "y", 20, 8))
    assert "HOLE_OUT_OF_BOUNDS" not in errs
    # x=38 + 2 = 40 == L ok; x=39 + 2 = 41 > L rejected (would pass against W=80)
    errs2, _, _ = _sem_codes(_sem_spec(40, 80, 10, "y", 39, 5))
    assert "HOLE_OUT_OF_BOUNDS" in errs2
    # z=9.5 + 2 = 11.5 > Z_extent 10 rejected (would pass against W=80)
    errs3, _, _ = _sem_codes(_sem_spec(40, 80, 10, "y", 20, 9.5))
    assert "HOLE_OUT_OF_BOUNDS" in errs3


def test_explicit_xy_axis_y_multibox_uses_tallest_box_z_extent():
    # P02 L-bracket: base box height 8 + vertical plate height 60 (Z_extent = 60).
    # Original P02 (upper_hole_z=35) must stay valid.
    errs, _, _ = _sem_codes(P02_SPEC)
    assert errs == []
    # z=58 + 2.5 = 60.5 > 60 -> out of bounds
    bad = copy.deepcopy(P02_SPEC)
    for p in bad["parameters"]:
        if p["name"] == "upper_hole_z":
            p["value"] = 58
    errs2, _, _ = _sem_codes(bad)
    assert "HOLE_OUT_OF_BOUNDS" in errs2
    # x=78 + 2.5 = 80.5 > L=80 -> out of bounds
    bad2 = copy.deepcopy(P02_SPEC)
    for p in bad2["parameters"]:
        if p["name"] == "hole_x1":
            p["value"] = 78
    errs3, _, _ = _sem_codes(bad2)
    assert "HOLE_OUT_OF_BOUNDS" in errs3


def test_explicit_xy_axis_z_still_uses_length_and_width():
    errs, _, _ = _sem_codes(_sem_spec(40, 80, 10, "z", 38, 10))
    assert "HOLE_OUT_OF_BOUNDS" not in errs
    errs2, _, _ = _sem_codes(_sem_spec(40, 80, 10, "z", 39, 10))
    assert "HOLE_OUT_OF_BOUNDS" in errs2


# ===========================================================================
# B1-1: semantic layer — stale blocking question on confirmed user param
# ===========================================================================
def _add_question(doc, **kw):
    q = {
        "id": "Q1",
        "target_kind": "parameter",
        "target_id": "hole_d",
        "question": "孔径是否取 Ø6？",
        "blocking": True,
        "status": "open",
    }
    q.update(kw)
    doc["open_questions"].append(q)


def _set_param(doc, name, **kw):
    for p in doc["parameters"]:
        if p["name"] == name:
            p.update(kw)
            return
    raise KeyError(name)


def test_b1_semantic_blocking_question_on_confirmed_user_param_is_warning_only():
    doc = copy.deepcopy(P01_SPEC)
    _add_question(doc, target_id="hole_d")  # hole_d is source=user, confirmed=true in P01
    structural, sem = validate_spec(doc)
    assert structural == []
    assert sem.ok, sem.error_codes()
    assert sem.blocks_codegen is False
    assert "OPEN_QUESTION_ON_CONFIRMED_PARAM" in sem.warning_codes()
    # must not block codegen
    sem2 = ensure_codegen_ready(doc)
    assert sem2.ok and not sem2.blocks_codegen


def test_b1_semantic_unconfirmed_critical_ai_default_still_blocks():
    doc = copy.deepcopy(P01_SPEC)
    _set_param(doc, "hole_inset", source="ai_default", confirmed=False, criticality="critical")
    _add_question(doc, target_id="hole_inset", question="孔中心距边是否 10 mm？")
    errs, warns, blocked = _sem_codes(doc)
    assert errs == []
    assert blocked is True
    assert "BLOCKED_UNCONFIRMED_CRITICAL" in warns
    assert "OPEN_QUESTION_ON_CONFIRMED_PARAM" not in warns


def test_b1_semantic_mixed_stale_and_real_blocker():
    doc = copy.deepcopy(P01_SPEC)
    _set_param(doc, "hole_inset", source="ai_default", confirmed=False, criticality="critical")
    _add_question(doc, id="Q1", target_id="hole_inset", question="孔中心距边是否 10 mm？")
    _add_question(doc, id="Q2", target_id="hole_d", question="孔径是否 Ø6？（参数已确认，陈旧问题）")
    errs, warns, blocked = _sem_codes(doc)
    assert errs == []
    assert blocked is True  # the real ai_default critical blocker is still enforced
    assert "BLOCKED_UNCONFIRMED_CRITICAL" in warns
    assert "OPEN_QUESTION_ON_CONFIRMED_PARAM" in warns


def test_b1_semantic_non_user_or_resolved_questions_are_not_downgraded():
    # secondary ai_default (unconfirmed, non-user) -> not this warning code
    doc = copy.deepcopy(P01_SPEC)
    _set_param(doc, "corner_r", source="ai_default", confirmed=False, criticality="secondary")
    _add_question(doc, target_id="corner_r", question="圆角是否 R5？")
    errs, warns, blocked = _sem_codes(doc)
    assert errs == []
    assert blocked is False  # secondary default never blocks
    assert "OPEN_QUESTION_ON_CONFIRMED_PARAM" not in warns
    # resolved question on a user-confirmed param -> not this warning either
    doc2 = copy.deepcopy(P01_SPEC)
    _add_question(doc2, target_id="hole_d", status="resolved", answer="确认")
    errs2, warns2, blocked2 = _sem_codes(doc2)
    assert errs2 == [] and blocked2 is False
    assert "OPEN_QUESTION_ON_CONFIRMED_PARAM" not in warns2


# ===========================================================================
# B1-2: agent — stale clarify question must not hold a valid spec in CLARIFYING
# ===========================================================================
class ScriptedTransport:
    """MockLLM transport returning scripted assistant contents in order."""

    def __init__(self, contents: list[str]):
        self.contents = list(contents)
        self.calls: list[dict] = []

    def __call__(self, url, headers, payload, timeout):
        self.calls.append({"url": url, "headers": dict(headers), "payload": copy.deepcopy(payload)})
        content = self.contents.pop(0) if self.contents else "not valid json"
        envelope = {
            "id": "chatcmpl-mock",
            "model": "mock-1",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        return 200, json.dumps(envelope)


def _make_orch(tmp_path, contents, *, sandbox_config):
    from ais.llm import LLMClient, LLMConfig

    store = ProjectStore(tmp_path / "data")
    pid = store.create_project("D/B1 测试项目")["project_id"]
    transport = ScriptedTransport(contents)
    cfg = LLMConfig(
        mode="local",
        provider="mock",
        base_url="http://127.0.0.1:11434/v1",
        model="mock-1",
        api_key="",
    )
    client = LLMClient(cfg, transport=transport)
    orch = SingleAgentOrchestrator(client, store, sandbox_config=sandbox_config)
    return orch, store, pid, transport


def _clarify_json(spec, questions, need=True):
    return json.dumps({"need_clarification": need, "questions": questions, "spec": spec}, ensure_ascii=False)


def _script_json(script):
    return json.dumps({"script": script, "explanation": "mock"}, ensure_ascii=False)


def _ready_spec() -> dict:
    """P01 spec: every parameter is source=user, confirmed=true (codegen-ready)."""
    return copy.deepcopy(P01_SPEC)


def test_b1_agent_stale_question_on_confirmed_param_skips_clarifying_and_codegens(tmp_path, sandbox_config):
    stale_q = [
        {
            "id": "Q1",
            "parameter": "hole_inset",
            "question": "四角孔的孔中心距相邻两边多少？建议 10 mm（参数其实已确认）",
            "suggested_value": 10,
            "unit": "mm",
        }
    ]
    contents = [_clarify_json(_ready_spec(), stale_q, need=True), _script_json(P01_SCRIPT)]
    orch, store, pid, transport = _make_orch(tmp_path, contents, sandbox_config=sandbox_config)

    r = orch.generate(pid, "做一个 100×60×8 的安装板，四角 4 个 Ø6 通孔，孔距边 10，圆角 R5")
    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass"
    assert r.passed is True and r.version == 1
    assert r.questions == []
    assert r.llm_calls == 2 and len(transport.calls) == 2  # clarify + codegen, no extra clarify round
    assert [h["to"] for h in r.state_history] == [
        "CLARIFYING",  # initial state entered on user_text_received
        "SPEC_READY",
        "GENERATED",
        "EXECUTED",
        "CHECKED",
        "PREVIEW_READY",
    ]
    meta = store.load_project(pid)
    assert meta["state"] == "PREVIEW_READY"
    warnings = meta["agent"].get("validation_warnings") or []
    assert any(w.get("code") == "OPEN_QUESTION_ON_CONFIRMED_PARAM" and "hole_inset" in w.get("message", "") for w in warnings)


def test_b1_agent_mixed_questions_keep_unconfirmed_secondary_only(tmp_path, sandbox_config):
    # corner_r becomes a secondary ai_default (valid, non-blocking); hole_d stays user-confirmed.
    spec = _ready_spec()
    for p in spec["parameters"]:
        if p["name"] == "corner_r":
            p["source"] = "ai_default"
            p["confirmed"] = False
            p["criticality"] = "secondary"
    spec["assumptions"].append(
        {"id": "A3", "text": "圆角半径取默认 R5", "source": "ai_default", "affects": ["corner_r"]}
    )
    structural, sem = validate_spec(spec)
    assert structural == [] and sem.ok and sem.blocks_codegen is False

    questions = [
        {"id": "Q1", "parameter": "hole_d", "question": "孔径是否 Ø6？（已确认用户参数）", "suggested_value": 6, "unit": "mm"},
        {"id": "Q2", "parameter": "corner_r", "question": "圆角半径是否取 R5？", "suggested_value": 5, "unit": "mm"},
    ]
    contents = [_clarify_json(spec, questions, need=True)]
    orch, store, pid, transport = _make_orch(tmp_path, contents, sandbox_config=sandbox_config)

    r = orch.generate(pid, "做一个 100×60×8 的安装板，四角 4 个 Ø6 通孔，孔距边 10")
    assert r.state == "CLARIFYING" and r.outcome == "clarifying"
    assert len(r.questions) == 1 and r.questions[0]["parameter"] == "corner_r"
    assert r.llm_calls == 1 and len(transport.calls) == 1  # no CodeGen before confirm
    meta = store.load_project(pid)
    assert [q["parameter"] for q in meta["agent"]["pending_questions"]] == ["corner_r"]
    warnings = meta["agent"].get("validation_warnings") or []
    assert any(w.get("code") == "OPEN_QUESTION_ON_CONFIRMED_PARAM" and "hole_d" in w.get("message", "") for w in warnings)

    # confirming the remaining real question unlocks CodeGen -> first pass
    transport.contents.append(_script_json(P01_SCRIPT))
    r2 = orch.confirm(pid, {"corner_r": 5})
    assert r2.state == "PREVIEW_READY" and r2.outcome == "first_pass"
    assert r2.passed is True


def test_b1_agent_real_ai_default_blocker_still_clarifies(tmp_path, sandbox_config):
    # Regression guard: an unconfirmed critical ai_default must still block.
    spec = _ready_spec()
    for p in spec["parameters"]:
        if p["name"] == "hole_inset":
            p["source"] = "ai_default"
            p["confirmed"] = False
            p["criticality"] = "critical"
    spec["open_questions"] = [
        {
            "id": "Q1",
            "target_kind": "parameter",
            "target_id": "hole_inset",
            "question": "四角通孔的孔中心距相邻两边多少？建议 10 mm",
            "blocking": True,
            "status": "open",
        }
    ]
    contents = [
        _clarify_json(
            spec,
            [{"id": "Q1", "parameter": "hole_inset", "question": "孔距边多少？", "suggested_value": 10, "unit": "mm"}],
            need=True,
        )
    ]
    orch, store, pid, transport = _make_orch(tmp_path, contents, sandbox_config=sandbox_config)
    r = orch.generate(pid, "做一个 100×60×8 的安装板，四角 4 个 Ø6 通孔")
    assert r.state == "CLARIFYING" and r.outcome == "clarifying"
    assert len(r.questions) == 1 and r.questions[0]["parameter"] == "hole_inset"
    assert r.llm_calls == 1 and len(transport.calls) == 1


def test_b1_agent_spec_stale_open_question_warning_is_traced_on_codegen_path(tmp_path, sandbox_config):
    # The spec itself carries a stale blocking open_question on a confirmed param
    # (semantic warning only), and the LLM sets need_clarification=false -> codegen.
    spec = _ready_spec()
    spec["open_questions"] = [
        {
            "id": "Q1",
            "target_kind": "parameter",
            "target_id": "hole_d",
            "question": "孔径是否 Ø6？（陈旧问题）",
            "blocking": True,
            "status": "open",
        }
    ]
    contents = [_clarify_json(spec, [], need=False), _script_json(P01_SCRIPT)]
    orch, store, pid, transport = _make_orch(tmp_path, contents, sandbox_config=sandbox_config)
    r = orch.generate(pid, "做一个 100×60×8 的安装板，四角 4 个 Ø6 通孔，孔距边 10，圆角 R5")
    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass"
    meta = store.load_project(pid)
    codes = [w.get("code") for w in (meta["agent"].get("validation_warnings") or [])]
    assert "OPEN_QUESTION_ON_CONFIRMED_PARAM" in codes
