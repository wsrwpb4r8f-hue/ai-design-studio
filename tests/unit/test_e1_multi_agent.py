"""E1 多智能体真编排（10 Agent 真链路 + 8 机制 + 4 上限）契约单测。

覆盖（对应 handoff brief / 神里绫华 #661 E1）：
  1. 10 个 Agent 角色全齐且可真实执行（Requirement / Vision / Prompt / Planning /
     CAD / Engineering / Review / Rendering / File / Coordinator），非空壳 dict；
  2. 端到端 10 Agent 真链路：需求抽取 → 草图预检 → 提示词优化/矛盾/路线 →
     参数校验与 DAG 规划 → build123d 真实建模 → STEP/STL 真导出 → 工程知识库/
     惯量/悬垂 → 几何评审 → 本地软件光栅预览 PNG / 转台关键帧 / Blender dry-run 包 →
     产物字节级复核 → File 交付清单（SHA-256 指纹）；
  3. 8 项机制逐项实测：多步骤 DAG 规划（依赖顺序 / 跳过 / 重排 / 返工重规划）、
     真实工具调用、每步后置结果检查、瞬态失败指数退避重试（确定性错误不重试）、
     中间结果落盘 + SHA-256 指纹 + 断点恢复（篡改 fail-closed）、结构化进度事件、
     关键操作确认门禁（未批准绝不执行）、四类硬上限（循环/步数、超时/时间预算、
     资源字节/文件数/步输出大小、权限工具白名单/路径穿越）；
  4. 诚实边界：不调用任何 LLM/VLM/Blender/FEA/外网；Vision 无图时 not_executed；
     FEA/CFD performed=false；Blender manifest dry_run=true/executed=false；
  5. 守卫：11 个受保护文件 + `ais/server.py` 相对 `642a9d6`（原基线 `5ff53ba`）严格 0 字节；
     `pyproject.toml` 0 字节；新文件 AST 零新依赖；socket 拦截零外呼；
     新文件零本机路径/密钥；`docs/PROGRESS.md` E1 行置顶且 E1→统一挂载→D7→…→D1 相对顺序保留。
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import math
import socket
import subprocess
import time
import zipfile
from pathlib import Path

import numpy as np
import pytest

from ais.agents import (
    AGENT_ROLES,
    GuardConfig,
    GuardrailViolation,
    MultiAgentOrchestrator,
    OrchestrationError,
    OrchestrationRequest,
    PermissionPolicy,
    PlanStep,
    PlanningError,
    ReviewFailure,
    TaskPlan,
    TransientToolError,
    DeterministicToolError,
    build_agent_roster,
)
from ais.agents.artifacts import ArtifactStore
from ais.agents.contracts import (
    ERR_CHECKPOINT_CORRUPTED,
    ERR_CHECKPOINT_NOT_FOUND,
    ERR_CONFIRMATION_HANDLER_MISSING,
    ERR_LOOP_LIMIT,
    ERR_MAX_STEPS,
    ERR_PERMISSION_PATH,
    ERR_PERMISSION_TOOL,
    ERR_RESOURCE_BYTES,
    ERR_RESOURCE_FILES,
    ERR_RESOURCE_STEP_OUTPUT,
    ERR_RESULT_CHECK_FAILED,
    ERR_REVIEW_REJECTED,
    ERR_REVIEW_REWORK_EXHAUSTED,
    ERR_STEP_TIMEOUT,
    ERR_TIME_BUDGET,
    STATUS_AWAITING_CONFIRMATION,
    STATUS_BLOCKED_BY_CONFIRMATION,
    STATUS_FAILED,
    STATUS_INTERRUPTED,
    STATUS_SKIPPED,
    STATUS_SUCCEEDED,
)
from ais.agents.orchestrator import ToolRegistry
from ais.agents.roles import (
    CADAgent,
    FileAgent,
    PlanningAgent,
    PromptAgent,
    ReviewAgent,
    ToolResult,
)
from ais.engineering import advanced_analysis as AA
from ais.engineering import advanced_surfaces as AS
from ais.intake.image_probe import encode_png_rgb, parse_png_dimensions
from ais.templates.builders import BBOX_TOLERANCE_MM, VOLUME_REL_TOLERANCE

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMMIT = "642a9d6"  # origin/main with D1–D7 + unified mount (原基线 5ff53ba; full sha below for git cat-file)
BASE_COMMIT_FULL = "642a9d6f8c74cd9decf27964f2eab999e27b6bd9"

TEXT = "设计一个 60×40 的铝制散热片底座，底板厚 4 mm，8 片鳍片，鳍片厚 2 mm、高 20 mm，CNC 加工，批量 10 件"
PARAMS = {
    "length": 60.0,
    "width": 40.0,
    "base_t": 4.0,
    "fin_count": 8,
    "fin_t": 2.0,
    "fin_h": 20.0,
    "fin_pitch": 4.5,
}

PROTECTED = [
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

NEW_FILES = [
    REPO_ROOT / "ais" / "agents" / "__init__.py",
    REPO_ROOT / "ais" / "agents" / "contracts.py",
    REPO_ROOT / "ais" / "agents" / "guards.py",
    REPO_ROOT / "ais" / "agents" / "artifacts.py",
    REPO_ROOT / "ais" / "agents" / "checkpoint.py",
    REPO_ROOT / "ais" / "agents" / "roles.py",
    REPO_ROOT / "ais" / "agents" / "orchestrator.py",
    REPO_ROOT / "docs" / "E1_MULTI_AGENT_AUDIT.md",
    Path(__file__).resolve(),
]


# =========================================================================== #
# helpers & fixtures
# =========================================================================== #
def make_sketch_png(width: int = 320, height: int = 240) -> bytes:
    img = np.full((height, width, 3), 250, dtype=np.uint8)
    img[40:44, 30:290] = 30
    img[40:200, 30:34] = 30
    img[60:64, 80:240] = 30
    img[40:200, 240:244] = 30
    img[150:200, 120:124] = 30
    img[40:200, 196:200] = 30
    return encode_png_rgb(width, height, img)


def base_request(output_dir: str, *, with_image: bool = True, **kw) -> OrchestrationRequest:
    return OrchestrationRequest(
        text=TEXT,
        output_dir=output_dir,
        params=dict(PARAMS),
        image_bytes=make_sketch_png() if with_image else None,
        image_filename="sketch.png",
        image_content_type="image/png",
        **kw,
    )


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def e2e(tmp_path_factory):
    td = tmp_path_factory.mktemp("e1_e2e")
    events: list[dict] = []
    orch = MultiAgentOrchestrator(progress_callback=events.append)
    req = base_request(str(td), with_image=True)
    t0 = time.time()
    res = orch.run(req)
    return {"td": td, "events": events, "orch": orch, "req": req, "res": res, "wall_s": time.time() - t0}


class _FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


# =========================================================================== #
# 1) 10 Agent roster — real classes, not dict placeholders
# =========================================================================== #
def test_ten_agent_roster_is_real_and_whitelisted():
    roster = build_agent_roster()
    assert tuple(roster.keys()) == AGENT_ROLES
    assert len(roster) == 10
    registry = ToolRegistry()
    all_tools: set[str] = set()
    for role, agent in roster.items():
        assert agent.role == role
        desc = agent.describe()
        assert desc["role"] == role and desc["description"]
        assert isinstance(desc["execution_mode"], str) and desc["execution_mode"]
        # real callable class methods, not empty placeholder dicts
        assert agent.__class__.__module__ == "ais.agents.roles"
        if role != "Coordinator":
            assert len(agent.tools()) >= 1, f"{role} has no executable tools"
            for tool in agent.tools():
                assert registry.owner_of(tool) == role
                assert registry.policy.is_allowed(role, tool)
                all_tools.add(tool)
        else:
            assert agent.tools() == ()
            assert "orchestrator.schedule" in desc["tools"]
    # every registry tool has exactly one owner and is whitelisted for that role
    assert len(all_tools) == 19
    for tool, owner in registry._owner.items():
        assert registry.policy.is_allowed(owner, tool)
    # 10 roles: 9 executing agents with real tools + Coordinator rule engine
    assert {r for r in roster if r != "Coordinator"} == {
        "Requirement", "Vision", "Prompt", "Planning", "CAD", "Engineering", "Review", "Rendering", "File"
    }


# =========================================================================== #
# 2) 端到端 10 Agent 真链路
# =========================================================================== #
def test_e2e_ten_agent_pipeline_real_execution(e2e):
    res = e2e["res"]
    assert res.status == STATUS_SUCCEEDED, res.error
    assert res.error is None
    assert len(res.steps) == 18
    assert all(s["status"] == STATUS_SUCCEEDED for s in res.steps), [s["step_id"] for s in res.steps if s["status"] != "succeeded"]
    assert all(s["attempts"] == 1 for s in res.steps)
    # all 10 agents executed in the pipeline
    assert set(res.agents.keys()) == set(AGENT_ROLES)
    for role in AGENT_ROLES:
        assert res.agents[role]["executed"] is True, f"agent {role} did not execute"
        assert res.agents[role]["steps_succeeded"] or role == "Coordinator"
    # ---- Requirement ----
    req_out = res.step("req.extract")["output"]
    assert req_out["template_id"] == "heatsink_fin_base"
    assert req_out["template_match_basis"] == "keyword:散热"
    assert req_out["llm_used"] is False
    assert req_out["requirement"]["values"]["process"] == "cnc_milling"
    assert req_out["requirement"]["values"]["material"] == "aluminum_6061_t6"
    # ---- Vision (real sketch preflight) ----
    vis = res.step("vision.preflight")["output"]
    assert vis["status"] == "ok"
    assert vis["resolution"]["width_px"] == 320 and vis["resolution"]["height_px"] == 240
    assert vis["quality"]["verdict"] == "ok"
    assert vis["dimension_recognition"]["executed"] is False
    assert vis["vlm_connected"] is False and vis["geometry_generated"] is False
    # ---- Prompt ----
    p_opt = res.step("prompt.optimize")["output"]
    assert p_opt["hash_verified"] is True and p_opt["original_text_preserved"] is True
    assert 0.0 <= p_opt["completeness"] <= 1.0
    p_con = res.step("prompt.contradictions")["output"]
    assert p_con["rules_checked"] == 18 and p_con["critical_count"] == 0 and p_con["state_unchanged"] is True
    p_rt = res.step("prompt.routes")["output"]
    assert p_rt["route_count"] >= 4 and p_rt["rule_based"] is True and p_rt["simulation_performed"] is False
    # ---- Planning ----
    p_val = res.step("planning.validate_params")["output"]
    assert p_val["resolved_params"] == PARAMS
    assert p_val["defaults_applied"] == []
    assert p_val["template_category"] == "thermal"
    # ---- CAD (real build123d / OCCT) ----
    build = res.step("cad.build")["output"]["build"]
    assert build["ok"] is True and build["is_valid"] is True
    assert build["solid_count"] == 1 and build["expected_solid_count"] == 1
    assert build["bbox_mm"]["size"] == [60.0, 40.0, 24.0]
    assert build["volume_mm3"] == pytest.approx(28800.0, abs=1e-6)
    assert build["bbox_max_error_mm"] <= BBOX_TOLERANCE_MM
    assert build["volume_rel_error"] <= VOLUME_REL_TOLERANCE
    step_out = res.step("cad.export_step")["output"]
    assert step_out["bytes"] > 1000 and step_out["header"] == "ISO-10303-21;"
    assert step_out["manifold_solid_brep_count"] == 1
    stl_out = res.step("cad.export_stl")["output"]
    assert stl_out["binary"] is True and stl_out["triangles"] > 0
    assert stl_out["bytes"] == stl_out["expected_bytes"] == 84 + 50 * stl_out["triangles"]
    # ---- Engineering ----
    eng_kb = res.step("eng.kb_rules")["output"]
    assert eng_kb["summary"]["considered"] > 0
    assert eng_kb["metrics"]["wall_thickness_mm"] == 2.0  # min(base_t=4, fin_t=2)
    assert eng_kb["metrics"]["bbox_x_mm"] == 60.0 and eng_kb["metrics"]["bbox_z_mm"] == 24.0
    assert eng_kb["honest_limits"]["fea_3d_performed"] is False
    assert eng_kb["honest_limits"]["cfd_performed"] is False
    inertia = res.step("eng.inertia")["output"]["inertia"]
    assert inertia["executed"] is True and inertia["method"] == "occt_shape_mass_properties"
    assert inertia["mass_g"] == pytest.approx(28800.0 * 2.7 / 1000.0, rel=1e-6)  # 77.76 g
    assert inertia["centroid_mm"] == pytest.approx([30.0, 20.0, 10.0], abs=1e-6)
    assert res.step("eng.overhang")["output"]["overhang"]["support_risk"] == "none"
    # ---- Review ----
    rg = res.step("review.geometry")["output"]
    assert rg["passed"] is True and rg["failed_checks"] == []
    ra = res.step("review.artifacts")["output"]
    assert ra["passed"] is True and ra["failed_checks"] == []
    assert {"part.step", "part.stl", "preview.png", "animation.json", "blender_project.zip"} <= set(ra["verified_artifacts"])
    # ---- Rendering ----
    rr = res.step("render.raster")["output"]
    assert rr["renderer"] == "soft_raster_orthographic" and rr["blender_render_executed"] is False
    assert rr["width"] == 640 and rr["height"] == 480
    assert rr["stats"]["unique_colors"] >= 2 and rr["stats"]["coverage_fraction"] > 0.05
    anim = res.step("render.animation")["output"]["animation"]
    assert anim["keyframe_count"] == 5 and anim["frame_start"] == 1 and anim["frame_end"] == 24
    assert anim["rendered"] is False
    bb = res.step("render.blender_bundle")["output"]
    assert bb["bundle_manifest"]["dry_run"] is True and bb["bundle_manifest"]["executed"] is False
    assert bb["bundle_manifest"]["has_rendered_output"] is False
    assert bb["blender_render_executed"] is False
    # ---- File ----
    fp = res.step("file.package")["output"]
    assert fp["core_artifacts_present"] == {"part.step": True, "part.stl": True}
    assert fp["verification"]["all_ok"] is True
    # ---- honest boundaries ----
    hb = res.honest_boundaries
    assert hb["llm_api_called"] is False and hb["external_network_called"] is False
    assert hb["vlm_invoked"] is False and hb["dimension_recognition_performed"] is False
    assert hb["fea_3d_performed"] is False and hb["cfd_performed"] is False
    assert hb["blender_render_executed"] is False
    assert hb["blender_available"] is False  # honest probe on this machine
    # performance sanity: real E2E is fast (< 15 s)
    assert e2e["wall_s"] < 15.0


def test_e2e_artifacts_on_disk_sha256_and_external_reverification(e2e):
    td: Path = e2e["td"]
    res = e2e["res"]
    paths = [a["path"] for a in res.artifacts]
    assert paths == [
        "artifacts/part.step",
        "artifacts/part.stl",
        "artifacts/preview.png",
        "artifacts/animation.json",
        "artifacts/blender_project.zip",
        "artifacts/manifest.json",
    ]
    for art in res.artifacts:
        p = td / art["path"]
        assert p.is_file(), art["path"]
        raw = p.read_bytes()
        assert len(raw) == art["bytes"]
        assert hashlib.sha256(raw).hexdigest() == art["sha256"]
    # STEP independently re-read
    step_raw = (td / "artifacts/part.step").read_bytes()
    assert step_raw.startswith(b"ISO-10303-21;") and step_raw.rstrip().endswith(b"END-ISO-10303-21;")
    assert b"MANIFOLD_SOLID_BREP" in step_raw
    # STL independent binary parse
    stl_raw = (td / "artifacts/part.stl").read_bytes()
    tri = int.from_bytes(stl_raw[80:84], "little")
    assert len(stl_raw) == 84 + 50 * tri and tri > 0
    # PNG independent dimension parse
    png_raw = (td / "artifacts/preview.png").read_bytes()
    assert parse_png_dimensions(png_raw) == (640, 480)
    # animation JSON keyframes closure
    adoc = json.loads((td / "artifacts/animation.json").read_text(encoding="utf-8"))
    kfs = adoc["tracks"][0]["keyframes"]
    assert len(kfs) >= 2 and kfs[0]["frame"] == 1 and kfs[-1]["frame"] == 24
    assert abs((kfs[-1]["rotation_deg"][2] - kfs[0]["rotation_deg"][2]) - 360.0) < 1e-6
    # Blender zip structure + honesty
    zf = zipfile.ZipFile(io.BytesIO((td / "artifacts/blender_project.zip").read_bytes()))
    assert sorted(zf.namelist()) == ["README_BLENDER.txt", "assets/part.stl", "render_scene.py", "scene_manifest.json"]
    man = json.loads(zf.read("scene_manifest.json"))
    assert man["dry_run"] is True and man["executed"] is False and man["has_rendered_output"] is False
    assert hashlib.sha256(zf.read("assets/part.stl")).hexdigest() == hashlib.sha256(stl_raw).hexdigest()
    ast.parse(zf.read("render_scene.py").decode("utf-8"))
    # manifest.json reflects the other 5 artifacts and full verification
    manifest = json.loads((td / "artifacts/manifest.json").read_text(encoding="utf-8"))
    assert manifest["artifact_count"] == 5
    assert manifest["artifacts_total_bytes"] == sum(a["bytes"] for a in res.artifacts[:5])
    assert manifest["verification"]["all_ok"] is True and manifest["verification"]["count"] == 5
    assert [a["path"] for a in manifest["artifacts"]] == paths[:5]
    assert manifest["honest_boundaries"]["llm_api_called"] is False
    assert manifest["honest_boundaries"]["blender_render_executed"] is False
    # checkpoint step outputs are SHA-256 pinned to files on disk
    ckpt = json.loads((td / "checkpoint.json").read_text(encoding="utf-8"))
    assert ckpt["status"] == "succeeded"
    assert len(ckpt["step_results"]) == 18
    for sid, meta in ckpt["step_results"].items():
        f = td / "artifacts" / "steps" / f"{sid}.json"
        assert f.is_file()
        assert sha256_file(f) == meta["output_sha256"]


def test_e2e_progress_events_structured_and_monotonic(e2e):
    res = e2e["res"]
    events = res.events
    assert events == e2e["events"], "progress callback events must equal result events"
    assert events[0]["event"] == "run_started" and events[-1]["event"] == "run_finished"
    assert events[-1]["status"] == STATUS_SUCCEEDED and events[-1]["percent"] == 100.0
    # every started step gets a succeeded event, with agent/step_index/total/elapsed
    starts = [e for e in events if e["event"] == "step_started"]
    succ = [e for e in events if e["event"] == "step_succeeded"]
    assert len(starts) == len(succ) == 18
    assert [e["step_id"] for e in starts] == [e["step_id"] for e in succ]
    assert len({e["step_id"] for e in succ}) == 18
    for e in succ:
        assert e["agent"] in AGENT_ROLES
        assert 1 <= e["step_index"] <= 18 and e["total_steps"] == 18
        assert 0.0 <= e["percent"] <= 100.0
        assert e["elapsed_ms"] >= 0.0 and e["seq"] > 0
    percents = [e["percent"] for e in events]
    assert percents == sorted(percents), "progress percent must be monotonic non-decreasing"
    assert percents[0] == 0.0 and percents[-1] == 100.0
    # monotonic seq and events.jsonl equals result.events
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    lines = [json.loads(ln) for ln in (e2e["td"] / "events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert lines == events
    snap = e2e["orch"].latest_snapshot
    assert snap["event"] == "run_finished" and snap["percent"] == 100.0 and snap["seq"] == events[-1]["seq"]
    assert res.progress["completed_steps"] == 18 and res.progress["total_steps"] == 18
    assert res.progress["percent"] == 100.0 and res.progress["status"] == STATUS_SUCCEEDED


def test_vision_no_image_is_honest_not_executed(tmp_path):
    orch = MultiAgentOrchestrator()
    res = orch.run(base_request(str(tmp_path), with_image=False))
    assert res.status == STATUS_SUCCEEDED, res.error
    out = res.step("vision.preflight")["output"]
    assert out["status"] == "not_executed" and out["reason"] == "no_image_input"
    assert out["dimension_recognition_performed"] is False and out["vlm_invoked"] is False
    assert res.agents["Vision"]["executed"] is True


def test_vision_real_preflight_runs_on_provided_sketch(e2e):
    vis = e2e["res"].step("vision.preflight")["output"]
    assert vis["status"] == "ok"
    assert vis["image"]["sha256"] == hashlib.sha256(make_sketch_png()).hexdigest()
    assert vis["image"]["magic_signature"] == "image/png"
    assert vis["quality"]["backend"] in ("pillow", "stdlib")
    assert vis["quality"]["verdict"] == "ok"
    assert len(vis["clarification_questions"]) >= 1


# =========================================================================== #
# 3) planning DAG: validate / dependency order / skip / reorder / cycle
# =========================================================================== #
def test_planning_dag_covers_all_agents_and_topological_order():
    plan = PlanningAgent().build_plan(OrchestrationRequest(text=TEXT, output_dir="unused", params=PARAMS))
    agents = {s.agent for s in plan.steps}
    assert agents == set(AGENT_ROLES) - {"Coordinator"}
    order = plan.topological_order()
    assert len(order) == len(plan.steps) == 18
    pos = {sid: i for i, sid in enumerate(order)}
    for step in plan.steps:
        for dep in step.depends_on:
            assert pos[dep] < pos[step.step_id], f"{dep} must run before {step.step_id}"
    # explicit dependency chain checks
    assert pos["planning.validate_params"] < pos["cad.build"] < pos["cad.export_step"] < pos["review.artifacts"]
    assert pos["cad.build"] < pos["eng.kb_rules"] < pos["review.geometry"] < pos["render.raster"]
    assert pos["render.blender_bundle"] < pos["review.artifacts"] < pos["file.package"]
    # real catalog template name is attached by validate_params (checked in e2e), plan version pinned
    assert plan.plan_version == "e1.plan.v1"


def test_planning_skip_optional_and_reject_non_optional():
    plan = PlanningAgent().build_plan(OrchestrationRequest(text=TEXT, output_dir="unused", params=PARAMS))
    skipped = plan.skip(["render.raster", "render.animation", "render.blender_bundle"], reason="test")
    assert set(skipped.skipped) == {"render.raster", "render.animation", "render.blender_bundle"}
    order = skipped.topological_order()
    assert "render.raster" not in order and "file.package" in order
    # review.artifacts stays active and its skipped dependencies are ignored for ordering
    assert order.index("file.package") > order.index("review.artifacts")
    with pytest.raises(PlanningError) as ei:
        plan.skip(["cad.build"])
    assert ei.value.code == "STEP_NOT_OPTIONAL"
    with pytest.raises(PlanningError) as ei:
        plan.skip(["no.such.step"])
    assert ei.value.code == "PLAN_UNKNOWN_STEP"


def test_planning_reorder_valid_and_invalid():
    plan = PlanningAgent().build_plan(OrchestrationRequest(text=TEXT, output_dir="unused", params=PARAMS))
    order = plan.topological_order()
    # swap the two independent engineering steps
    i1, i2 = order.index("eng.inertia"), order.index("eng.overhang")
    swapped = list(order)
    swapped[i1], swapped[i2] = swapped[i2], swapped[i1]
    reordered = plan.reorder(swapped)
    new_order = reordered.topological_order()
    assert new_order.index("eng.overhang") < new_order.index("eng.inertia")
    # invalid: dependent before dependency
    bad = list(order)
    bad.remove("cad.export_step")
    bad.insert(bad.index("cad.build"), "cad.export_step")
    with pytest.raises(PlanningError) as ei:
        plan.reorder(bad)
    assert ei.value.code == "PLAN_REORDER_INVALID"
    # invalid: missing / duplicate ids
    with pytest.raises(PlanningError) as ei:
        plan.reorder(order[:-1])
    assert ei.value.code == "PLAN_REORDER_INVALID"
    dup = order + ["cad.build"]
    with pytest.raises(PlanningError) as ei:
        plan.reorder(dup)
    assert ei.value.code == "PLAN_REORDER_INVALID"


def test_task_plan_invalid_graphs_rejected():
    a = PlanStep("a", "CAD", "cad.build", ("b",))
    b = PlanStep("b", "CAD", "cad.export_step", ("a",))
    with pytest.raises(PlanningError) as ei:
        TaskPlan(steps=(a, b)).validate()
    assert ei.value.code == "PLAN_CYCLE"
    with pytest.raises(PlanningError) as ei:
        TaskPlan(steps=(PlanStep("a", "CAD", "cad.build", ("ghost",)),)).validate()
    assert ei.value.code == "PLAN_UNKNOWN_DEPENDENCY"
    with pytest.raises(PlanningError) as ei:
        TaskPlan(steps=(PlanStep("a", "CAD", "cad.build"), PlanStep("a", "CAD", "cad.build"))).validate()
    assert ei.value.code == "PLAN_DUPLICATE_STEP"
    with pytest.raises(PlanningError) as ei:
        TaskPlan(steps=(PlanStep("a", "UnknownRole", "cad.build"),)).validate()
    assert ei.value.code == "PLAN_UNKNOWN_AGENT"
    with pytest.raises(PlanningError) as ei:
        TaskPlan(steps=(PlanStep("a", "CAD", "cad.build", (), requires_confirmation=True, high_risk_action="rm_rf"),)).validate()
    assert ei.value.code == "UNKNOWN_RED_LINE_ACTION"


def test_skip_optional_rendering_steps_runner(tmp_path):
    orch = MultiAgentOrchestrator()
    req = base_request(str(tmp_path), skip_steps=("render.raster", "render.animation", "render.blender_bundle"))
    res = orch.run(req)
    assert res.status == STATUS_SUCCEEDED, res.error
    for sid in ("render.raster", "render.animation", "render.blender_bundle"):
        assert res.step(sid)["status"] == STATUS_SKIPPED
        assert res.step(sid)["detail"]["reason"] == "request.skip_steps"
    assert res.step("review.artifacts")["status"] == STATUS_SUCCEEDED
    assert res.step("file.package")["status"] == STATUS_SUCCEEDED
    assert [a["path"] for a in res.artifacts] == ["artifacts/part.step", "artifacts/part.stl", "artifacts/manifest.json"]
    ra = res.step("review.artifacts")["output"]
    assert ra["passed"] is True
    assert any(c["id"] in ("preview_png_optional", "animation_optional", "blender_bundle_optional") for c in ra["checks"])
    assert res.progress["completed_steps"] == 18 and res.progress["percent"] == 100.0
    ev = [e for e in res.events if e["event"] == "step_skipped"]
    assert {e["step_id"] for e in ev} == {"render.raster", "render.animation", "render.blender_bundle"}


def test_reorder_override_changes_execution_order(tmp_path):
    base_order = PlanningAgent().build_plan(OrchestrationRequest(text=TEXT, output_dir="u", params=PARAMS)).topological_order()
    swapped = list(base_order)
    i1, i2 = swapped.index("eng.inertia"), swapped.index("eng.overhang")
    swapped[i1], swapped[i2] = swapped[i2], swapped[i1]
    orch = MultiAgentOrchestrator()
    res = orch.run(base_request(str(tmp_path), plan_order_override=tuple(swapped)))
    assert res.status == STATUS_SUCCEEDED, res.error
    started = [e["step_id"] for e in res.events if e["event"] == "step_started"]
    assert started.index("eng.overhang") < started.index("eng.inertia")
    assert [s["step_id"] for s in res.steps][i1] == "eng.overhang"


# =========================================================================== #
# 4) failure retry (transient only, exponential backoff) + result check
# =========================================================================== #
class _FlakyCAD(CADAgent):
    def __init__(self, fail_times: int):
        super().__init__()
        self.fail_times = fail_times
        self.calls = 0

    def _tool_build(self, ctx):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise TransientToolError("TRANSIENT_IO", f"simulated transient failure #{self.calls}")
        return super()._tool_build(ctx)


def test_transient_failure_retries_with_exponential_backoff(tmp_path):
    reg = ToolRegistry()
    flaky = _FlakyCAD(2)
    reg.agents["CAD"] = flaky
    sleeps: list[float] = []
    orch = MultiAgentOrchestrator(registry=reg, sleeper=sleeps.append, guards=GuardConfig(max_retries=2, retry_backoff_base_s=0.05, retry_backoff_max_s=0.5))
    res = orch.run(base_request(str(tmp_path)))
    assert res.status == STATUS_SUCCEEDED, res.error
    assert flaky.calls == 3
    st = res.step("cad.build")
    assert st["status"] == STATUS_SUCCEEDED and st["attempts"] == 3
    assert sleeps == [0.05, 0.1]  # exponential backoff 0.05 -> 0.1
    assert res.counters["retry_count"] == 2
    assert res.counters["retry_backoff_total_s"] == pytest.approx(0.15)
    retries = [e for e in res.events if e["event"] == "step_retry"]
    assert len(retries) == 2
    assert [e["detail"]["delay_s"] for e in retries] == [0.05, 0.1]
    assert [e["detail"]["attempt"] for e in retries] == [1, 2]
    assert all(e["detail"]["error"]["code"] == "TRANSIENT_IO" for e in retries)


def test_transient_retry_exhausted_fails_bounded(tmp_path):
    reg = ToolRegistry()
    flaky = _FlakyCAD(99)
    reg.agents["CAD"] = flaky
    sleeps: list[float] = []
    orch = MultiAgentOrchestrator(registry=reg, sleeper=sleeps.append, guards=GuardConfig(max_retries=1, retry_backoff_base_s=0.05))
    res = orch.run(base_request(str(tmp_path)))
    assert res.status == STATUS_FAILED
    assert res.error["code"] == "TRANSIENT_IO"
    assert res.error["details"]["retries_exhausted"] is True
    assert res.error["details"]["attempts"] == 2
    assert flaky.calls == 2 and sleeps == [0.05]
    assert res.step("cad.build")["status"] == STATUS_FAILED and res.step("cad.build")["attempts"] == 2
    # downstream steps never executed
    assert res.step("cad.export_step")["status"] == "pending"


def test_deterministic_error_is_never_retried(tmp_path):
    class DeadCAD(CADAgent):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def _tool_build(self, ctx):
            self.calls += 1
            raise DeterministicToolError("DET_BAD", "deterministic stop")

    reg = ToolRegistry()
    dead = DeadCAD()
    reg.agents["CAD"] = dead
    sleeps: list[float] = []
    orch = MultiAgentOrchestrator(registry=reg, sleeper=sleeps.append)
    res = orch.run(base_request(str(tmp_path)))
    assert res.status == STATUS_FAILED and res.error["code"] == "DET_BAD"
    assert dead.calls == 1 and sleeps == []
    assert res.step("cad.build")["attempts"] == 1
    assert not any(e["event"] == "step_retry" for e in res.events)
    assert res.counters["retry_count"] == 0


def test_post_check_failure_fails_step_without_retry(tmp_path):
    class BogusCAD(CADAgent):
        def _tool_build(self, ctx):
            return ToolResult(
                output={
                    "agent": "CAD",
                    "status": "failed",
                    "llm_used": False,
                    "build": {
                        "ok": False,
                        "is_valid": False,
                        "solid_count": 0,
                        "expected_solid_count": 1,
                        "volume_mm3": 0.0,
                        "bbox_max_error_mm": 9.0,
                        "volume_rel_error": 1.0,
                        "error": {"code": "SIMULATED_INVALID_BUILD"},
                    },
                },
                bb_patch={},
            )

    reg = ToolRegistry()
    reg.agents["CAD"] = BogusCAD()
    orch = MultiAgentOrchestrator(registry=reg)
    res = orch.run(base_request(str(tmp_path)))
    assert res.status == STATUS_FAILED
    assert res.error["code"] == ERR_RESULT_CHECK_FAILED
    st = res.step("cad.build")
    assert st["status"] == STATUS_FAILED and st["attempts"] == 1
    failed_ids = {c["id"] for c in st["checks"] if not c["passed"]}
    assert {"build_ok", "shape_valid", "solid_count", "volume_positive", "bbox_analytic_match", "volume_analytic_match"} <= failed_ids
    assert set(res.error["details"]["failed_check_ids"]) == failed_ids
    # no downstream step ran
    assert res.step("cad.export_step")["status"] == "pending"


def test_requirement_invalid_inputs_fail_honestly(tmp_path):
    orch = MultiAgentOrchestrator()
    # invalid template parameters -> deterministic failure at planning.validate_params (not retried)
    res = orch.run(OrchestrationRequest(text=TEXT, output_dir=str(tmp_path / "badp"), params={"length": 0.1}))
    assert res.status == STATUS_FAILED and res.error["code"] == "INVALID_PARAMS"
    st = res.step("planning.validate_params")
    assert st["attempts"] == 1 and st["error"]["code"] == "INVALID_PARAMS"
    assert st["error"]["details"]["issues"][0]["code"] == "PARAM_OUT_OF_RANGE"
    # unknown template_id
    res2 = orch.run(OrchestrationRequest(text=TEXT, output_dir=str(tmp_path / "badt"), template_id="nope"))
    assert res2.status == STATUS_FAILED and res2.error["code"] == "UNKNOWN_TEMPLATE"
    # text with no recognizable part type
    res3 = orch.run(OrchestrationRequest(text="做一个东西", output_dir=str(tmp_path / "notext")))
    assert res3.status == STATUS_FAILED and res3.error["code"] == "TEMPLATE_NOT_IDENTIFIED"
    # empty requirement text
    res4 = orch.run(OrchestrationRequest(text="   ", output_dir=str(tmp_path / "empty")))
    assert res4.status == STATUS_FAILED and res4.error["code"] == "INVALID_REQUEST"


# =========================================================================== #
# 5) review rework (bounded) + exhaustion
# =========================================================================== #
class _FlakyReview(ReviewAgent):
    def __init__(self, fail_times: int):
        super().__init__()
        self.fail_times = fail_times
        self.calls = 0

    def _tool_geometry(self, ctx):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ReviewFailure(
                "simulated geometry review rejection",
                findings=[{"id": "build_valid", "passed": False, "reworkable": True}],
                reworkable=True,
            )
        return super()._tool_geometry(ctx)


def test_review_failure_triggers_bounded_rework_and_passes(tmp_path):
    reg = ToolRegistry()
    reviewer = _FlakyReview(1)
    reg.agents["Review"] = reviewer
    orch = MultiAgentOrchestrator(registry=reg)
    res = orch.run(base_request(str(tmp_path)))
    assert res.status == STATUS_SUCCEEDED, res.error
    assert reviewer.calls == 2
    assert res.counters["rework_rounds"] == 1
    assert res.step("cad.build")["attempts"] == 2  # rebuilt by the rework plan
    assert res.step("review.geometry")["status"] == STATUS_SUCCEEDED
    assert res.counters["attempts_used"] == 23  # 18 steps + 5 reworked steps
    rework_events = [e for e in res.events if e["event"] == "rework_scheduled"]
    assert len(rework_events) == 1
    assert rework_events[0]["detail"]["rework_round"] == 1
    assert rework_events[0]["detail"]["reset_steps"] == ["cad.build", "eng.kb_rules", "eng.inertia", "eng.overhang", "review.geometry"]


def test_review_rework_exhausted_is_bounded_and_honest(tmp_path):
    reg = ToolRegistry()
    reviewer = _FlakyReview(99)
    reg.agents["Review"] = reviewer
    orch = MultiAgentOrchestrator(registry=reg, guards=GuardConfig(max_rework_rounds=1))
    res = orch.run(base_request(str(tmp_path / "a")))
    assert res.status == STATUS_FAILED
    assert res.error["code"] == ERR_REVIEW_REWORK_EXHAUSTED
    assert reviewer.calls == 2  # initial + one rework review
    assert res.counters["rework_rounds"] == 1
    assert res.step("review.geometry")["status"] == STATUS_FAILED
    # rework disabled entirely -> plain review rejection, single attempt
    reg2 = ToolRegistry()
    reviewer2 = _FlakyReview(99)
    reg2.agents["Review"] = reviewer2
    orch2 = MultiAgentOrchestrator(registry=reg2)
    res2 = orch2.run(base_request(str(tmp_path / "b"), rework_enabled=False))
    assert res2.status == STATUS_FAILED and res2.error["code"] == ERR_REVIEW_REJECTED
    assert reviewer2.calls == 1 and res2.counters["rework_rounds"] == 0


# =========================================================================== #
# 6) loop / step budget guardrail
# =========================================================================== #
def test_guardrail_loop_limit_stops_endless_rework(tmp_path):
    reg = ToolRegistry()
    reviewer = _FlakyReview(99)
    reg.agents["Review"] = reviewer
    orch = MultiAgentOrchestrator(registry=reg, guards=GuardConfig(max_rework_rounds=10, max_loop_repeats=2))
    res = orch.run(base_request(str(tmp_path)))
    assert res.status == STATUS_FAILED
    assert res.error["code"] == ERR_LOOP_LIMIT
    assert res.error["details"]["agent"] == "CAD" and res.error["details"]["tool"] == "cad.build"
    assert res.error["details"]["invocations"] == 3 and res.error["details"]["max_loop_repeats"] == 2
    assert reviewer.calls == 2 and res.counters["rework_rounds"] == 2
    assert any(e["event"] == "guardrail_triggered" and e["detail"]["code"] == ERR_LOOP_LIMIT for e in res.events)


def test_guardrail_max_total_steps(tmp_path):
    orch = MultiAgentOrchestrator(guards=GuardConfig(max_total_steps=5))
    res = orch.run(base_request(str(tmp_path)))
    assert res.status == STATUS_FAILED and res.error["code"] == ERR_MAX_STEPS
    assert res.counters["attempts_used"] == 5
    assert res.error["details"]["max_total_steps"] == 5
    succeeded = [s["step_id"] for s in res.steps if s["status"] == STATUS_SUCCEEDED]
    assert len(succeeded) == 5 and succeeded[-1] == "prompt.routes"
    blocked = res.step("planning.validate_params")
    assert blocked["status"] == STATUS_FAILED and blocked["error"]["code"] == ERR_MAX_STEPS
    assert res.step("cad.build")["status"] == "pending"


# =========================================================================== #
# 7) time budget / step timeout guardrail (deterministic fake clock)
# =========================================================================== #
class _SlowCAD(CADAgent):
    def __init__(self, clock: _FakeClock, advance_s: float):
        super().__init__()
        self.clock = clock
        self.advance_s = advance_s

    def _tool_build(self, ctx):
        self.clock.t += self.advance_s
        return super()._tool_build(ctx)


def test_guardrail_total_time_budget(tmp_path):
    clock = _FakeClock()
    reg = ToolRegistry()
    reg.agents["CAD"] = _SlowCAD(clock, 40.0)
    orch = MultiAgentOrchestrator(registry=reg, clock=clock, guards=GuardConfig(total_timeout_s=30.0, step_timeout_s=60.0))
    res = orch.run(base_request(str(tmp_path)))
    assert res.status == STATUS_FAILED and res.error["code"] == ERR_TIME_BUDGET
    assert res.error["details"]["total_timeout_s"] == 30.0
    assert res.error["details"]["elapsed_ms"] == pytest.approx(40000.0, abs=1.0)
    assert res.step("cad.export_step")["status"] == "pending"
    assert any(e["event"] == "guardrail_triggered" and e["detail"]["code"] == ERR_TIME_BUDGET for e in res.events)


def test_guardrail_step_timeout(tmp_path):
    clock = _FakeClock()
    reg = ToolRegistry()
    reg.agents["CAD"] = _SlowCAD(clock, 2.0)
    orch = MultiAgentOrchestrator(registry=reg, clock=clock, guards=GuardConfig(total_timeout_s=100.0, step_timeout_s=1.0))
    res = orch.run(base_request(str(tmp_path)))
    assert res.status == STATUS_FAILED and res.error["code"] == ERR_STEP_TIMEOUT
    assert res.error["details"]["step_id"] == "cad.build"
    assert res.error["details"]["elapsed_ms"] == pytest.approx(2000.0, abs=1.0)
    assert res.step("cad.build")["status"] == STATUS_FAILED


# =========================================================================== #
# 8) resource limits guardrail (bytes / files / step output size)
# =========================================================================== #
def test_guardrail_resource_file_and_byte_limits(tmp_path):
    orch = MultiAgentOrchestrator(guards=GuardConfig(max_files=3))
    res = orch.run(base_request(str(tmp_path / "files")))
    assert res.status == STATUS_FAILED and res.error["code"] == ERR_RESOURCE_FILES
    assert res.error["details"]["would_be_files"] == 4 and res.error["details"]["max_files"] == 3
    assert res.error["details"]["path"] == "artifacts/animation.json"
    # only 3 artifacts were written before refusing the 4th
    assert len(res.artifacts) == 3 and res.step("render.animation")["status"] == STATUS_FAILED

    orch2 = MultiAgentOrchestrator(guards=GuardConfig(max_output_bytes=50000))
    res2 = orch2.run(base_request(str(tmp_path / "bytes")))
    assert res2.status == STATUS_FAILED and res2.error["code"] == ERR_RESOURCE_BYTES
    assert res2.error["details"]["would_be_bytes"] == 128556 and res2.error["details"]["max_output_bytes"] == 50000
    assert res2.artifacts == []  # refused BEFORE writing the oversized STEP


def test_guardrail_step_output_size_cap(tmp_path):
    from ais.agents.roles import RequirementAgent

    class HugeRequirement(RequirementAgent):
        def _tool_extract(self, ctx):
            res = super()._tool_extract(ctx)
            res.output["blob"] = "x" * 6000
            return res

    reg = ToolRegistry()
    reg.agents["Requirement"] = HugeRequirement()
    orch = MultiAgentOrchestrator(registry=reg, guards=GuardConfig(max_step_output_bytes=5000))
    res = orch.run(base_request(str(tmp_path)))
    assert res.status == STATUS_FAILED and res.error["code"] == ERR_RESOURCE_STEP_OUTPUT
    assert res.step("req.extract")["status"] == STATUS_FAILED
    assert res.error["details"]["max_step_output_bytes"] == 5000


def test_artifact_store_limits_do_not_leave_files_on_disk(tmp_path):
    policy = PermissionPolicy()
    store = ArtifactStore(tmp_path, policy, max_output_bytes=100, max_files=2)
    with pytest.raises(GuardrailViolation) as ei:
        store.write_bytes("artifacts/big.json", b"x" * 200, kind="json", producer_step="s")
    assert ei.value.code == ERR_RESOURCE_BYTES
    assert not (tmp_path / "artifacts" / "big.json").exists()
    # overwrite same path does not double-count file count
    r1 = store.write_bytes("artifacts/a.json", b"12345", kind="json", producer_step="s1")
    r2 = store.write_bytes("artifacts/a.json", b"1234567", kind="json", producer_step="s2")
    assert store.file_count == 1 and store.total_bytes == 7
    assert r1["sha256"] != r2["sha256"] and store.get("artifacts/a.json").producer_step == "s2"
    store.write_bytes("artifacts/c.json", b"x", kind="json", producer_step="s")
    assert store.file_count == 2 and store.total_bytes == 8
    with pytest.raises(GuardrailViolation) as ei:
        store.write_bytes("artifacts/d.json", b"x", kind="json", producer_step="s")
    assert ei.value.code == ERR_RESOURCE_FILES
    # verify_all catches on-disk tampering
    (tmp_path / "artifacts" / "a.json").write_bytes(b"tampered")
    ver = store.verify_all()
    assert ver["all_ok"] is False
    assert any(not it["sha256_match"] for it in ver["items"])


# =========================================================================== #
# 9) permission whitelist guardrail (tool + path containment)
# =========================================================================== #
def test_permission_whitelist_tool_denied_end_to_end(tmp_path):
    policy = PermissionPolicy()
    for role, tool in (("CAD", "file.high_risk_action"), ("File", "cad.build"), ("Vision", "requirement.extract"), ("Coordinator", "cad.build")):
        with pytest.raises(GuardrailViolation) as ei:
            policy.check_tool(role, tool)
        assert ei.value.code == ERR_PERMISSION_TOOL
    policy.check_tool("CAD", "cad.build")  # allowed
    policy.check_tool("Coordinator", "orchestrator.schedule")  # wildcard allowed

    # end-to-end: a plan step where CAD tries to call a File tool is refused before any execution
    base = PlanningAgent().build_plan(OrchestrationRequest(text=TEXT, output_dir="u", params=PARAMS))
    evil = TaskPlan(steps=tuple(list(base.steps) + [PlanStep("evil.step", "CAD", "file.high_risk_action", ("file.package",))])).validate()
    orch = MultiAgentOrchestrator()
    res = orch.run(base_request(str(tmp_path)), plan=evil)
    assert res.status == STATUS_FAILED and res.error["code"] == ERR_PERMISSION_TOOL
    assert res.error["details"]["role"] == "CAD" and res.error["details"]["tool"] == "file.high_risk_action"
    assert res.step("evil.step")["status"] == STATUS_FAILED
    # all normal steps had already completed; the forbidden step never dispatched
    assert res.step("file.package")["status"] == STATUS_SUCCEEDED


def test_permission_path_containment_and_traversal_blocked(tmp_path):
    root = tmp_path / "run"
    root.mkdir()
    policy = PermissionPolicy()
    bad_paths = [
        "../escape.json",
        "/abs/escape.json",
        "artifacts/../../escape.json",
        "artifacts/..heavy.json" if False else "artifacts/../x.json",
        "artifacts\\x.json",
        "artifacts/x.exe",
        "artifacts/x\x00.json",
        "",
        "inputs/sketch.png",
        "checkpoint.json",
        "artifacts",
    ]
    for bad in bad_paths:
        with pytest.raises(GuardrailViolation) as ei:
            policy.resolve_rel_path(root, bad)
        assert ei.value.code == ERR_PERMISSION_PATH, bad
    rel, target = policy.resolve_rel_path(root, "artifacts/part.step")
    assert rel == "artifacts/part.step" and target == (root / "artifacts/part.step").resolve()

    # end-to-end: a tool trying to write outside the run directory is blocked and leaves nothing behind
    class EvilFile(FileAgent):
        def _tool_package(self, ctx):
            ctx.artifacts.write_bytes("../escape.json", b"{}", kind="x", producer_step=ctx.step_id)

    reg = ToolRegistry()
    reg.agents["File"] = EvilFile()
    orch = MultiAgentOrchestrator(registry=reg)
    res = orch.run(base_request(str(tmp_path / "contained")))
    assert res.status == STATUS_FAILED and res.error["code"] == ERR_PERMISSION_PATH
    assert res.error["details"]["path"] == "../escape.json"
    assert not (tmp_path / "escape.json").exists()
    assert not (tmp_path / "contained" / ".." / "escape.json").exists()


# =========================================================================== #
# 10) confirmation gate (red-line actions never execute unapproved)
# =========================================================================== #
def test_confirmation_gate_pauses_and_resume_does_not_execute_unapproved(tmp_path):
    calls: list[dict] = []

    def handler(payload):
        calls.append(dict(payload))
        return {"published": True}

    req = base_request(
        str(tmp_path),
        high_risk_actions=[{"action": "publish_github", "payload": {"repo": "example/demo", "tag": "v1"}, "reason": "发布示例"}],
        action_handlers={"publish_github": handler},
    )
    orch = MultiAgentOrchestrator()
    res = orch.run(req)
    assert res.status == STATUS_AWAITING_CONFIRMATION
    assert calls == [], "red-line handler must NEVER execute while awaiting confirmation"
    conf = res.confirmation
    assert conf["status"] == "pending" and conf["action"] == "publish_github"
    assert conf["request_id"].startswith("apr_") and conf["step_id"] == "file.confirm.0"
    assert conf["payload_sha256"] == hashlib.sha256(json.dumps(conf["payload"], sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    assert res.step("file.confirm.0")["status"] == STATUS_AWAITING_CONFIRMATION
    assert res.step("file.package")["status"] == STATUS_SUCCEEDED
    audit = [json.loads(ln) for ln in (tmp_path / "approvals.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [a["event"] for a in audit] == ["request"]
    ckpt = json.loads((tmp_path / "checkpoint.json").read_text(encoding="utf-8"))
    assert ckpt["status"] == STATUS_AWAITING_CONFIRMATION and ckpt["confirmation"]["status"] == "pending"
    # resume without approval: still paused, same request id, no duplicate request, still zero side effect
    res2 = orch.resume(str(tmp_path), request=req)
    assert res2.status == STATUS_AWAITING_CONFIRMATION and calls == []
    assert res2.confirmation["request_id"] == conf["request_id"]
    audit2 = [json.loads(ln) for ln in (tmp_path / "approvals.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [a["event"] for a in audit2] == ["request"]


def test_confirmation_gate_approve_executes_exactly_once(tmp_path):
    calls: list[dict] = []

    def handler(payload):
        calls.append(dict(payload))
        return {"published_tag": payload.get("tag")}

    req = base_request(
        str(tmp_path),
        high_risk_actions=[{"action": "publish_github", "payload": {"repo": "example/demo", "tag": "v1"}, "reason": "发布示例"}],
        action_handlers={"publish_github": handler},
    )
    orch = MultiAgentOrchestrator()
    paused = orch.run(req)
    rid = paused.confirmation["request_id"]
    dec = orch.approve(rid, decided_by="tester")
    assert dec["status"] == "approved" and dec["decided_by"] == "tester"
    res = orch.resume(str(tmp_path), request=req)
    assert res.status == STATUS_SUCCEEDED, res.error
    assert calls == [{"repo": "example/demo", "tag": "v1"}]
    st = res.step("file.confirm.0")
    assert st["status"] == STATUS_SUCCEEDED and st["output"]["executed"] is True
    assert st["output"]["request_status"] == "approved" and st["output"]["action"] == "publish_github"
    assert res.confirmation["status"] == "approved"
    audit = [json.loads(ln) for ln in (tmp_path / "approvals.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [a["event"] for a in audit] == ["request", "decision", "executed"]
    assert audit[1]["decision"] == "approved" and audit[2]["executed"] is True
    # idempotent resume of succeeded run does not execute again
    again = orch.resume(str(tmp_path), request=req)
    assert again.status == STATUS_SUCCEEDED and len(calls) == 1


def test_confirmation_gate_reject_blocks_execution(tmp_path):
    calls: list[dict] = []
    req = base_request(
        str(tmp_path),
        high_risk_actions=[{"action": "delete_file", "payload": {"path": "artifacts/tmp.json"}, "reason": "清理示例"}],
        action_handlers={"delete_file": lambda p: calls.append(dict(p))},
    )
    orch = MultiAgentOrchestrator()
    paused = orch.run(req)
    orch.reject(paused.confirmation["request_id"], decided_by="tester")
    res = orch.resume(str(tmp_path), request=req)
    assert res.status == STATUS_BLOCKED_BY_CONFIRMATION
    assert calls == []
    st = res.step("file.confirm.0")
    assert st["status"] == "blocked" and st["error"]["code"] == "CONFIRMATION_REJECTED"
    assert res.confirmation["status"] == "rejected"
    audit = [json.loads(ln) for ln in (tmp_path / "approvals.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [a["event"] for a in audit] == ["request", "decision"]
    assert audit[1]["decision"] == "rejected"
    # rejected run is not resumable
    with pytest.raises(OrchestrationError) as ei:
        orch.resume(str(tmp_path), request=req)
    assert ei.value.code == "RUN_NOT_RESUMABLE"


def test_confirmation_gate_cross_instance_and_handler_missing(tmp_path):
    calls: list[dict] = []

    def handler(payload):
        calls.append(dict(payload))
        return {"ok": True}

    req = base_request(
        str(tmp_path / "a"),
        high_risk_actions=[{"action": "spend_money", "payload": {"amount_cny": 10}, "reason": "示例费用"}],
        action_handlers={"spend_money": handler},
    )
    orch_a = MultiAgentOrchestrator()
    paused = orch_a.run(req)
    rid = paused.confirmation["request_id"]
    # a different orchestrator instance can resume, approve and continue
    orch_b = MultiAgentOrchestrator()
    still = orch_b.resume(str(tmp_path / "a"))
    assert still.status == STATUS_AWAITING_CONFIRMATION and calls == []
    orch_b.approve(rid, decided_by="cross-instance")
    done = orch_b.resume(str(tmp_path / "a"), request=req)
    assert done.status == STATUS_SUCCEEDED and calls == [{"amount_cny": 10}]
    audit = [json.loads(ln) for ln in (tmp_path / "a" / "approvals.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [a["event"] for a in audit] == ["request", "decision", "executed"]

    # approved but no handler available on resume -> honest deterministic failure (never executed)
    req2 = base_request(
        str(tmp_path / "b"),
        high_risk_actions=[{"action": "install_software", "payload": {"name": "demo"}, "reason": "示例安装"}],
        action_handlers={"install_software": lambda p: calls.append(dict(p))},
    )
    orch_c = MultiAgentOrchestrator()
    paused2 = orch_c.run(req2)
    orch_c.approve(paused2.confirmation["request_id"])
    failed = orch_c.resume(str(tmp_path / "b"))  # reconstructed request has no handlers
    assert failed.status == STATUS_FAILED and failed.error["code"] == ERR_CONFIRMATION_HANDLER_MISSING
    assert len(calls) == 1
    # unknown red-line action is rejected at plan time
    with pytest.raises(PlanningError) as ei:
        PlanningAgent().build_plan(
            OrchestrationRequest(text=TEXT, output_dir="u", params=PARAMS, high_risk_actions=[{"action": "rm_rf", "payload": {}, "reason": "x"}])
        )
    assert ei.value.code == "UNKNOWN_RED_LINE_ACTION"


# =========================================================================== #
# 11) checkpoint / resume (interrupt, no re-execution, tamper fail-closed)
# =========================================================================== #
class _CountingCAD(CADAgent):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def _tool_build(self, ctx):
        self.calls += 1
        return super()._tool_build(ctx)


def test_checkpoint_interrupt_and_resume_continues_without_reexecution(tmp_path):
    reg = ToolRegistry()
    counter = _CountingCAD()
    reg.agents["CAD"] = counter
    orch = MultiAgentOrchestrator(registry=reg)
    req = base_request(str(tmp_path), stop_after_step="cad.build")
    paused = orch.run(req)
    assert paused.status == STATUS_INTERRUPTED
    assert counter.calls == 1
    assert paused.step("cad.build")["status"] == STATUS_SUCCEEDED
    assert paused.step("cad.export_step")["status"] == "pending"
    assert (tmp_path / "checkpoint.json").is_file()
    ckpt = json.loads((tmp_path / "checkpoint.json").read_text(encoding="utf-8"))
    assert ckpt["status"] == STATUS_INTERRUPTED
    # resume continues from the checkpoint; cad.build is NOT re-executed
    resumed = orch.resume(str(tmp_path))
    assert resumed.status == STATUS_SUCCEEDED, resumed.error
    assert counter.calls == 1
    assert resumed.progress["completed_steps"] == 18 and resumed.progress["percent"] == 100.0
    assert any(e["event"] == "run_resumed" for e in resumed.events)
    assert any(e["event"] == "run_paused" for e in resumed.events)
    assert resumed.step("cad.build")["output"]["build"]["ok"] is True
    # every artifact is present and valid after resume
    manifest = json.loads((tmp_path / "artifacts/manifest.json").read_text(encoding="utf-8"))
    assert manifest["verification"]["all_ok"] is True and manifest["artifact_count"] == 5
    # idempotent resume after success
    again = orch.resume(str(tmp_path))
    assert again.status == STATUS_SUCCEEDED and counter.calls == 1


def test_checkpoint_tamper_and_missing_fail_closed(tmp_path):
    orch = MultiAgentOrchestrator()
    req = base_request(str(tmp_path), stop_after_step="cad.export_stl")
    paused = orch.run(req)
    assert paused.status == STATUS_INTERRUPTED
    # 1) tamper a persisted step output -> SHA-256 mismatch on resume
    step_file = tmp_path / "artifacts" / "steps" / "cad.build.json"
    doc = json.loads(step_file.read_text(encoding="utf-8"))
    doc["output"]["build"]["volume_mm3"] = 1.0
    step_file.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(OrchestrationError) as ei:
        orch.resume(str(tmp_path))
    assert ei.value.code == ERR_CHECKPOINT_CORRUPTED
    # 2) restore step output but tamper the binary artifact -> SHA-256 mismatch on artifact
    paused2 = MultiAgentOrchestrator().run(base_request(str(tmp_path / "b"), stop_after_step="cad.export_stl"))
    assert paused2.status == STATUS_INTERRUPTED
    stl = tmp_path / "b" / "artifacts" / "part.stl"
    data = bytearray(stl.read_bytes())
    data[100] ^= 0xFF
    stl.write_bytes(bytes(data))
    with pytest.raises(OrchestrationError) as ei:
        orch.resume(str(tmp_path / "b"))
    assert ei.value.code == ERR_CHECKPOINT_CORRUPTED
    # 3) missing checkpoint
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(OrchestrationError) as ei:
        orch.resume(str(empty))
    assert ei.value.code == ERR_CHECKPOINT_NOT_FOUND
    # 4) run refuses to clobber an existing run directory
    with pytest.raises(OrchestrationError) as ei:
        orch.run(base_request(str(tmp_path / "b")))
    assert ei.value.code == "RUN_DIR_IN_USE"


# =========================================================================== #
# 12) zero external network + zero new dependencies + protected files guards
# =========================================================================== #
def test_no_external_network_during_full_pipeline(tmp_path, monkeypatch):
    real_connect = socket.socket.connect

    def _blocked(self, *args, **kwargs):  # noqa: ANN001
        raise AssertionError("network call attempted during E1 orchestration")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    try:
        orch = MultiAgentOrchestrator()
        res = orch.run(base_request(str(tmp_path)))
        assert res.status == STATUS_SUCCEEDED, res.error
        assert res.honest_boundaries["external_network_called"] is False
    finally:
        monkeypatch.setattr(socket.socket, "connect", real_connect)
    assert socket.socket.connect is real_connect


def test_no_new_dependencies_ast_and_pyproject_zero():
    allowed_top = {
        "__future__", "os", "re", "io", "json", "math", "time", "uuid", "copy", "hashlib",
        "pathlib", "dataclasses", "typing", "zipfile", "contextlib", "collections",
        "numpy", "pytest", "ast", "socket", "subprocess", "ais",
    }
    for path in NEW_FILES:
        if path.suffix != ".py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
        extra = mods - allowed_top
        assert not extra, f"{path.name} added unexpected imports: {sorted(extra)}"
    for path in NEW_FILES[:7]:  # ais/agents/*.py only
        text = path.read_text(encoding="utf-8")
        for forbidden in ("import requests", "import urllib", "import httpx", "http.client", "import socket"):
            assert forbidden not in text, f"{path.name} contains {forbidden}"
    # pyproject.toml byte-identical vs base
    which = subprocess.run(["git", "cat-file", "-e", BASE_COMMIT_FULL + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20)
    if which.returncode == 0:
        diff = subprocess.run(
            ["git", "diff", "--numstat", BASE_COMMIT_FULL, "--", "pyproject.toml"],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=30,
        )
        assert diff.returncode == 0 and diff.stdout.strip() == "", f"pyproject.toml changed: {diff.stdout}"


def test_protected_files_and_server_py_zero_byte_diff():
    try:
        which = subprocess.run(["git", "cat-file", "-e", BASE_COMMIT_FULL + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20)
    except Exception:  # pragma: no cover
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")
    protected = [*PROTECTED, "ais/server.py"]
    diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT_FULL, "--", *protected], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30
    )
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"protected files / server.py changed vs base: {diff.stdout}"
    changed = subprocess.run(
        ["git", "status", "--porcelain", "--", *protected], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30
    )
    assert changed.returncode == 0
    assert changed.stdout.strip() == "", f"protected files / server.py touched: {changed.stdout}"
    for name in protected:
        assert (REPO_ROOT / name).stat().st_size > 0


def test_new_files_no_local_paths_or_secrets_and_progress_line():
    forbidden = [
        "/work" + "space",
        "." + "scratch",
        "/Us" + "ers/",
        "C:" + "\\",
        "sk-" + "live",
        "ghp" + "_",
        "github_" + "pat_",
        "/ho" + "me/",
        "/ro" + "ot/",
    ]
    for f in NEW_FILES:
        text = f.read_text(encoding="utf-8")
        for bad in forbidden:
            assert bad not in text, f"{f.name} contains forbidden local path/secret marker: {bad!r}"

    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    e1_line = next((ln for ln in progress if "E1" in ln and "feat/e1-multi-agent-orchestration" in ln), "")
    assert e1_line, "docs/PROGRESS.md 顶部缺少 E1 记录行"
    for token in (
        "E1",
        "feat/e1-multi-agent-orchestration",
        "ais/agents",
        "docs/E1_MULTI_AGENT_AUDIT.md",
        "tests/unit/test_e1_multi_agent.py",
        "5ff53ba",
        "10 Agent",
        "18 步",
        "0 字节",
    ):
        assert token in e1_line, f"PROGRESS E1 line missing token: {token}"
    assert e1_line.rstrip().endswith("| 后台任务（执行小唐12 的 brief） |")
    for bad in forbidden:
        assert bad not in e1_line
    idx_status = next(i for i, ln in enumerate(progress) if ln.startswith("## 当前状态"))
    bullets = [ln for ln in progress[idx_status + 1 :] if ln.startswith("- **")]
    e1_index = next((i for i, ln in enumerate(bullets) if "E1" in ln and "feat/e1-multi-agent-orchestration" in ln), -1)
    assert e1_index >= 0, "docs/PROGRESS.md 当前状态 missing E1 line"
    d7_index = next((i for i, ln in enumerate(bullets) if "D7" in ln and "feat/d7-surfaces-and-analysis" in ln), -1)
    d6_index = next((i for i, ln in enumerate(bullets) if "D6：开源结构补齐" in ln), -1)
    d5_index = next((i for i, ln in enumerate(bullets) if "D5：界面补齐" in ln), -1)
    d4_index = next((i for i, ln in enumerate(bullets) if "D4：工程文档补齐" in ln), -1)
    d3_index = next((i for i, ln in enumerate(bullets) if "D3：导出补齐" in ln), -1)
    d2_index = next((i for i, ln in enumerate(bullets) if "D2：提示词工程" in ln), -1)
    d1_index = next((i for i, ln in enumerate(bullets) if "D1：3D 查看器补齐" in ln), -1)
    mount_d_index = next((i for i, ln in enumerate(bullets) if "feat/mount-d-series-and-e2e" in ln), -1)
    # 相对顺序（按 #635 同口径最小放宽）：允许更新的条目（如 E3）排在 E1 之上，
    # 其下 E1 → 统一挂载 D 系列 → D7 → D6 → … → D1 连续保留。
    assert mount_d_index == e1_index + 1, "统一挂载 D 系列 line must immediately follow the E1 line"
    assert d7_index == mount_d_index + 1, "D7 line must immediately follow the 统一挂载 D 系列 line"
    assert d6_index == d7_index + 1
    assert d5_index == d6_index + 1
    assert d4_index == d5_index + 1
    assert d3_index == d4_index + 1
    assert d2_index == d3_index + 1
    assert d1_index == d2_index + 1


def test_e1_api_not_mounted_in_server(e2e):
    """E1 adds a pure-local library only — no HTTP route is mounted on ais/server.py."""
    from ais.server import create_app

    paths = set(create_app().openapi()["paths"].keys())
    assert not any("/agents" in p or "/orchestrator" in p or "/multi-agent" in p for p in paths)


def test_audit_doc_exists_and_covers_ten_agents_and_eight_mechanisms():
    doc = (REPO_ROOT / "docs" / "E1_MULTI_AGENT_AUDIT.md").read_text(encoding="utf-8")
    for role in AGENT_ROLES:
        assert role in doc, f"audit doc missing role {role}"
    for mechanism in (
        "DAG", "工具调用", "结果检查", "失败重试", "中间结果", "进度", "确认门禁", "上限",
        "LOOP_LIMIT_EXCEEDED", "MAX_STEPS_EXCEEDED", "TIME_BUDGET_EXCEEDED", "STEP_TIMEOUT",
        "RESOURCE_LIMIT_OUTPUT_BYTES", "RESOURCE_LIMIT_FILES", "PERMISSION_DENIED_TOOL", "PERMISSION_DENIED_PATH",
        "awaiting_confirmation", "未执行", "not_executed",
    ):
        assert mechanism in doc, f"audit doc missing mechanism/evidence token: {mechanism}"
