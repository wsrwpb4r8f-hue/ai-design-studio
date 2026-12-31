"""#140 端到端确定性链路集成测试（v2 估算 → 澄清 → v1 → build123d 建模 → C1–C5 自检 → DXF → 静态 GLB）。

# 确定性 mock evidence 端到端集成测试，不是真实 VLM 识别或真实浏览器渲染验证

⚠️ 诚实范围声明
----------------
本文件是 **确定性 mock evidence 端到端集成测试**：
  * 输入 v2 PartSpec（``docs/schema/examples/mounting_plate_from_image.v2.json``）
    及其中的 evidence / confidence / estimate_note 都是手写 mock 数据；
  * 用户澄清答复（「差不多 100 吧」/「确认，改为 120 mm」）是确定性字符串；
  * **没有**调用任何真实 VLM / 视觉模型 / 外部 API；
  * **没有**做真实浏览器 / WebGL / GPU 渲染验证（GLB 只做 JSON chunk 读回检查）。

每一步都是仓库现有真实管道：``ais.spec.v2_compat.downgrade_v2_to_v1``、
``ais.spec.v2_clarify.apply_clarification_reply``、未改动的 v1 ``validate_spec``、
``ais.pipeline.run_part``（沙箱子进程 + build123d 0.15.0 导出 STEP/STL）、
``ais.checks.assertions.run_checks``（C1–C5）、``ais.drawing.export_2d.export_drawing``
（真实 DXF + ezdxf 读回 DIMENSION/HATCH/TEXT/MTEXT）、``build123d.export_gltf``
（静态二进制 GLB，标准库 ``struct`` + ``json`` 读回 JSON chunk）。

七个独立步骤，每步打印一行结构化计数摘要 ``E2E_STEP_REPORT {json}``：

  Step 1 — v2 低置信度估算门禁（length confidence=0.45, confirmed=false, Q1 open blocking）
           → needs_clarification / blocks_codegen=True / v1_spec=None
  Step 2 — 含糊澄清「差不多 100 吧」被拦 → ambiguous_blocked，Q1 仍 open+blocking
  Step 3 — 明确澄清「确认，改为 120 mm」写回 → confirmed / downgraded / v1 length=120
           真过未改动 v1 validate_spec；两轮 audit_log + dropped_v2_fields + 溯源假设齐全
  Step 4 — build123d 0.15.0 真实建模（Step 3 v1 spec → 沙箱 → STEP + STL）
  Step 5 — 自检校验 C1–C5：硬门禁 C1–C4 PASS，包围盒长边 = 120.0 mm（≤0.01 mm）
  Step 6 — DXF 读回：DIMENSION ≥5 且含 120.0000 mm；HATCH==1（ANSI31 / 45° / 3.175 mm /
           净面积 480.0 mm²）；TEXT ≥7 + MTEXT ≥1
  Step 7 — 静态 GLB：字节数 >1 KB、animations == []、节点清单含唯一 ``mounting_plate``

样例导出写到 ``/workspace/.scratch/phase2-e2e-chain/``（= ``<repo>/../.scratch/phase2-e2e-chain``，
不入仓库）。本测试不修改任何现有 ``ais/`` / ``tests/`` / ``demos/`` / ``docs/`` 文件，
不调用真实 VLM，不安装依赖。
"""

from __future__ import annotations

import copy
import json
import math
import struct
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

ezdxf = pytest.importorskip("ezdxf")

from ais.checks.assertions import all_gates_pass, run_checks  # noqa: E402
from ais.drawing import DrawingOptions, export_drawing, summarize_dxf  # noqa: E402
from ais.engines.build123d_adapter import Build123dAdapter  # noqa: E402
from ais.pipeline import run_part  # noqa: E402
from ais.sandbox import SandboxConfig  # noqa: E402
from ais.spec import parameter_values, validate_spec  # noqa: E402
from ais.spec.v2_clarify import (  # noqa: E402
    apply_clarification_reply,
    run_mock_clarification_session,
)
from ais.spec.v2_compat import downgrade_v2_to_v1  # noqa: E402

HONESTY_NOTE = "确定性 mock evidence 端到端集成测试，不是真实 VLM 识别或真实浏览器渲染验证"

V2_EXAMPLE_PATH = REPO_ROOT / "docs" / "schema" / "examples" / "mounting_plate_from_image.v2.json"
P01_SCRIPT_PATH = REPO_ROOT / "tests" / "parts" / "scripts" / "P01.py"

# 样例导出目录（不入仓库）：<repo>/../.scratch/phase2-e2e-chain = /workspace/.scratch/phase2-e2e-chain
SCRATCH_DIR = REPO_ROOT.parent / ".scratch" / "phase2-e2e-chain"

# 期望最终值（澄清把 length 从 100 改为 120）
EXPECTED_LENGTH = 120.0
EXPECTED_WIDTH = 60.0
EXPECTED_THICKNESS = 8.0
EXPECTED_HATCH_AREA = EXPECTED_WIDTH * EXPECTED_THICKNESS  # 480.0 mm²
GLB_TARGET_NODE = "mounting_plate"


# --------------------------------------------------------------------------- #
# 结构化计数摘要：E2E_STEP_REPORT {json}
# --------------------------------------------------------------------------- #
@contextmanager
def e2e_step(step: int, title: str, metrics: dict[str, Any]) -> Iterator[None]:
    """Print one structured PASS/FAIL summary line per step, then re-raise failures."""
    try:
        yield
    except BaseException:
        print(
            "E2E_STEP_REPORT "
            + json.dumps(
                {"step": step, "title": title, "status": "FAIL", "metrics": metrics},
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ),
            flush=True,
        )
        raise
    else:
        print(
            "E2E_STEP_REPORT "
            + json.dumps(
                {"step": step, "title": title, "status": "PASS", "metrics": metrics},
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ),
            flush=True,
        )


def _r(value: float, ndigits: int = 4) -> float:
    return round(float(value), ndigits)


def _param(spec: dict[str, Any], name: str) -> dict[str, Any]:
    for p in spec.get("parameters", []):
        if isinstance(p, dict) and p.get("name") == name:
            return p
    raise AssertionError(f"parameter {name!r} not found in spec")


def _read_glb_json(path: Path) -> dict[str, Any]:
    """Minimal GLB reader returning the JSON chunk (stdlib struct + json only)."""
    data = path.read_bytes()
    assert len(data) >= 20, "GLB too small (< 20 bytes)"
    magic, version, length = struct.unpack_from("<4sII", data, 0)
    assert magic == b"glTF", f"bad GLB magic: {magic!r}"
    assert version == 2, f"unsupported GLB version: {version}"
    assert length == len(data), f"GLB header length {length} != file size {len(data)}"
    offset = 12
    while offset + 8 <= length:
        chunk_len, chunk_type = struct.unpack_from("<II", data, offset)
        offset += 8
        chunk = data[offset : offset + chunk_len]
        offset += chunk_len
        if chunk_type == 0x4E4F534A:  # 'JSON'
            return json.loads(chunk.decode("utf-8"))
    raise AssertionError("GLB has no JSON chunk")


# --------------------------------------------------------------------------- #
# Fixtures：按 Step 1 → 7 的真实数据流串起来（确定性 mock evidence）
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def v2_example() -> dict[str, Any]:
    return json.loads(V2_EXAMPLE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def v2_blurred(v2_example: dict[str, Any]) -> dict[str, Any]:
    """模糊尺寸件：length=100 / confidence=0.45 / confirmed=false + Q1 open blocking。"""
    doc = copy.deepcopy(v2_example)
    length = _param(doc, "length")
    length["value"] = 100
    length["confidence"] = 0.45
    length["confirmed"] = False
    doc["open_questions"].append(
        {
            "id": "Q1",
            "target_kind": "parameter",
            "target_id": "length",
            "question": "俯视图板长标注模糊，是否约为 100 mm？",
            "blocking": True,
            "status": "open",
            "reason": "unreadable",
        }
    )
    return doc


@pytest.fixture(scope="module")
def step1_downgrade(v2_blurred: dict[str, Any]):
    return downgrade_v2_to_v1(v2_blurred)


@pytest.fixture(scope="module")
def step2_round(v2_blurred: dict[str, Any]):
    return apply_clarification_reply(v2_blurred, "length", "差不多 100 吧", round_num=1)


@pytest.fixture(scope="module")
def step3_round(step2_round):
    return apply_clarification_reply(
        step2_round.v2_spec, "length", "确认，改为 120 mm", round_num=2
    )


@pytest.fixture(scope="module")
def step3_v1_spec(step3_round) -> dict[str, Any]:
    spec = step3_round.downgrade_result.v1_spec
    assert spec is not None, "Step 3 must produce a downgraded v1 spec"
    return spec


@pytest.fixture(scope="module")
def step4_run(step3_v1_spec: dict[str, Any], tmp_path_factory):
    """Step 4：用 Step 3 的 v1_spec 走仓库已有沙箱 + build123d 管线，导出 STEP + STL。"""
    SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
    artifact_dir = SCRATCH_DIR / "step4-build"
    sandbox_work_root = SCRATCH_DIR / "step4-sandbox-work"
    sandbox_work_root.mkdir(parents=True, exist_ok=True)
    script = P01_SCRIPT_PATH.read_text(encoding="utf-8")
    cfg = SandboxConfig(
        wall_seconds=60.0,
        cpu_seconds=40,
        workdir_root=str(sandbox_work_root),
    )
    return run_part(
        step3_v1_spec,
        script,
        params=parameter_values(step3_v1_spec),
        artifact_dir=artifact_dir,
        sandbox_config=cfg,
    )


@pytest.fixture(scope="module")
def step5_validation(step4_run, step3_v1_spec: dict[str, Any]):
    """Step 5：对 Step 4 产出的 STEP/STL 重新读回测量并跑真实 C1–C5 校验器。"""
    step_path = step4_run.build.get("step_path")
    stl_path = step4_run.build.get("stl_path")
    assert step_path and Path(step_path).is_file(), f"Step 4 STEP missing: {step_path}"
    assert stl_path and Path(stl_path).is_file(), f"Step 4 STL missing: {stl_path}"
    adapter = Build123dAdapter()
    measurement = adapter.measure(step_path)
    stl_validation = adapter.validate(stl_path, "stl")
    checks = run_checks(
        step3_v1_spec,
        measurement,
        stl_path=stl_path,
        stl_validation=stl_validation,
    )
    return {
        "measurement": measurement,
        "stl_validation": stl_validation,
        "checks": checks,
        "checks_by_id": {c.id: c for c in checks},
    }


@pytest.fixture(scope="module")
def step6_drawing(step3_v1_spec: dict[str, Any]):
    """Step 6：用 Step 3 的 v1_spec 真实导出 DXF 到 scratch 目录。"""
    out_dir = SCRATCH_DIR / "step6-dxf"
    out_dir.mkdir(parents=True, exist_ok=True)
    options = DrawingOptions(
        part_number="AIS-E2E",
        projection="first",
        scale=1.0,
        page="A3",
        formats=("dxf",),
        basename="mounting_plate_e2e",
    )
    result = export_drawing(spec=step3_v1_spec, out_dir=out_dir, options=options)
    return result


@pytest.fixture(scope="module")
def step7_glb(step4_run):
    """Step 7：把 Step 4 的 STEP 模型读回为 build123d 实体，导出静态二进制 GLB。"""
    bd = pytest.importorskip("build123d")
    step_path = step4_run.build.get("step_path")
    assert step_path and Path(step_path).is_file(), f"Step 4 STEP missing: {step_path}"
    out_dir = SCRATCH_DIR / "step7-glb"
    out_dir.mkdir(parents=True, exist_ok=True)
    glb_path = out_dir / f"{GLB_TARGET_NODE}.glb"

    shape = bd.import_step(step_path)
    shape.label = GLB_TARGET_NODE
    ok = bd.export_gltf(shape, str(glb_path), binary=True)
    assert ok is True, "build123d.export_gltf returned False"
    gltf = _read_glb_json(glb_path)
    return {"path": glb_path, "gltf": gltf, "bytes": glb_path.stat().st_size}


# --------------------------------------------------------------------------- #
# Step 1 — v2 低置信度估算门禁
# --------------------------------------------------------------------------- #
def test_step1_v2_low_confidence_gate(v2_blurred: dict[str, Any], step1_downgrade):
    length = _param(v2_blurred, "length")
    q1 = next((q for q in v2_blurred["open_questions"] if q.get("id") == "Q1"), None)
    metrics = {
        "length_value": length["value"],
        "length_confidence": length["confidence"],
        "length_confirmed": length["confirmed"],
        "q1_status": q1["status"] if q1 else None,
        "q1_blocking": q1["blocking"] if q1 else None,
        "status": step1_downgrade.status,
        "blocks_codegen": step1_downgrade.blocks_codegen,
        "v1_spec_present": step1_downgrade.v1_spec is not None,
        "clarification_questions": [
            {"target_id": q.target_id, "reason": q.reason, "confidence": q.confidence}
            for q in step1_downgrade.clarification_questions
        ],
    }
    with e2e_step(1, "v2 低置信度估算门禁", metrics):
        # 前置：模糊尺寸件确实是 length=100 / confidence=0.45 / confirmed=false / Q1 open blocking
        assert length["value"] == 100
        assert length["confidence"] == 0.45
        assert length["confirmed"] is False
        assert q1 is not None and q1["target_kind"] == "parameter" and q1["target_id"] == "length"
        assert q1["status"] == "open" and q1["blocking"] is True

        dr = step1_downgrade
        assert dr.ok is False
        assert dr.status == "needs_clarification"
        assert dr.blocks_codegen is True
        assert dr.v1_spec is None
        # 结构化澄清问题真的指向低置信度 length（confidence 0.45 < 阈值 0.80）
        lq = [q for q in dr.clarification_questions if q.target_id == "length"]
        assert len(lq) == 1
        assert lq[0].reason == "low_confidence"
        assert lq[0].confidence == 0.45
        assert lq[0].blocking is True


# --------------------------------------------------------------------------- #
# Step 2 — 含糊澄清被拦
# --------------------------------------------------------------------------- #
def test_step2_ambiguous_clarification_blocked(v2_blurred: dict[str, Any], step2_round):
    audit = step2_round.audit_log
    q1 = next((q for q in step2_round.v2_spec["open_questions"] if q.get("id") == "Q1"), None)
    length_after = _param(step2_round.v2_spec, "length")
    dr = step2_round.downgrade_result
    metrics = {
        "rounds": step2_round.rounds,
        "audit_entries": len(audit),
        "outcome": audit[0].outcome if audit else None,
        "audit_reason": audit[0].reason if audit else None,
        "blocks_codegen": dr.blocks_codegen,
        "downgrade_status": dr.status,
        "v1_spec_present": dr.v1_spec is not None,
        "q1_status": q1["status"] if q1 else None,
        "q1_blocking": q1["blocking"] if q1 else None,
        "length_value": length_after["value"],
        "length_confirmed": length_after["confirmed"],
    }
    with e2e_step(2, "含糊澄清被拦（差不多 100 吧）", metrics):
        assert step2_round.rounds == 1
        assert len(audit) == 1
        entry = audit[0]
        assert entry.round == 1
        assert entry.outcome == "ambiguous_blocked"
        assert entry.raw_reply == "差不多 100 吧"
        assert entry.old_value == 100 and entry.new_value == 100
        assert entry.old_confirmed is False and entry.new_confirmed is False
        assert "差不多" in entry.reason  # 含糊措辞触发，而非被读成确认 100
        assert entry.evidence_ref == "E1"

        assert dr.status == "needs_clarification"
        assert dr.blocks_codegen is True
        assert dr.v1_spec is None

        # Q1 仍 open+blocking；length 仍 100 且未确认
        assert q1 is not None and q1["status"] == "open" and q1["blocking"] is True
        assert length_after["value"] == 100 and length_after["confirmed"] is False

        # 入参不可变：原始模糊 v2 未被就地改动
        orig_q1 = [q for q in v2_blurred["open_questions"] if q["id"] == "Q1"][0]
        assert orig_q1["status"] == "open" and orig_q1["blocking"] is True
        assert _param(v2_blurred, "length")["confirmed"] is False


# --------------------------------------------------------------------------- #
# Step 3 — 明确澄清写回并降级为合法 v1
# --------------------------------------------------------------------------- #
def test_step3_explicit_clarification_downgrades_to_v1(
    v2_blurred: dict[str, Any], step2_round, step3_round
):
    dr = step3_round.downgrade_result
    v1 = dr.v1_spec
    assert v1 is not None
    length_v1 = _param(v1, "length")
    structural, sem = validate_spec(v1)
    combined_audit = list(step2_round.audit_log) + list(step3_round.audit_log)
    q1 = next((q for q in step3_round.v2_spec["open_questions"] if q.get("id") == "Q1"), None)
    assumptions_text = "\n".join(str(a.get("text", "")) for a in v1.get("assumptions", []))
    dropped = dr.dropped_v2_fields
    dropped_fields = sorted({str(d.get("field")) for d in dropped})
    dropped_paths = {str(d.get("path")) for d in dropped}
    metrics = {
        "rounds": step3_round.rounds,
        "audit_entries": len(combined_audit),
        "audit_round_outcomes": [[e.round, e.outcome] for e in combined_audit],
        "outcome": step3_round.audit_log[0].outcome,
        "downgrade_status": dr.status,
        "downgrade_ok": dr.ok,
        "blocks_codegen": dr.blocks_codegen,
        "v1_length": length_v1["value"],
        "v1_length_source": length_v1.get("source"),
        "v1_length_confirmed": length_v1.get("confirmed"),
        "v1_validate_structural_errors": len(structural),
        "v1_validate_ok": sem.ok,
        "v1_validate_blocks_codegen": sem.blocks_codegen,
        "v1_validate_errors": len(sem.errors),
        "q1_status": q1["status"] if q1 else None,
        "dropped_v2_fields_count": len(dropped),
        "dropped_fields": dropped_fields,
        "has_user_clarification_r2_assumption": "[用户澄清 r2]" in assumptions_text,
        "has_image_estimate_provenance": "图生估算溯源" in assumptions_text,
    }
    with e2e_step(3, "明确澄清写回并降级为合法 v1", metrics):
        assert step3_round.rounds == 2
        entry = step3_round.audit_log[0]
        assert entry.round == 2
        assert entry.outcome == "confirmed"
        assert entry.raw_reply == "确认，改为 120 mm"
        assert entry.old_value == 100 and entry.new_value == 120
        assert entry.old_confirmed is False and entry.new_confirmed is True
        assert entry.target_id == "length" and entry.question_id == "Q1"
        assert entry.evidence_ref == "E1"

        # 两轮完整 audit_log（round 1 被拦 + round 2 确认），字段齐全
        assert len(combined_audit) == 2
        r1, r2 = combined_audit
        assert (r1.round, r1.outcome) == (1, "ambiguous_blocked")
        assert (r2.round, r2.outcome) == (2, "confirmed")
        for e in combined_audit:
            for field in (
                "round",
                "target_kind",
                "target_id",
                "question_id",
                "raw_reply",
                "outcome",
                "old_value",
                "new_value",
                "old_confirmed",
                "new_confirmed",
                "reason",
                "evidence_ref",
            ):
                assert hasattr(e, field), f"audit entry missing field {field}"
            assert e.target_kind == "parameter" and e.target_id == "length"
            assert e.question_id == "Q1"
            assert e.evidence_ref == "E1"

        # 降级成功：status=downgraded，v1 length 被改写为 120
        assert dr.ok is True
        assert dr.status == "downgraded"
        assert dr.blocks_codegen is False
        assert v1 is not None
        assert length_v1["value"] == 120
        assert length_v1["source"] == "user" and length_v1["confirmed"] is True
        # v1 不能再带 v2 专属估算元数据
        for v2_only in ("confidence", "estimated", "evidence_ref", "estimate_note"):
            assert v2_only not in length_v1
        assert "input_mode" not in v1 and "evidence" not in v1
        assert v1["schema_version"] == "1.0"

        # Q1 已 resolved 且保留原问句与答案
        assert q1 is not None and q1["status"] == "resolved"
        assert q1.get("answer") == "确认，改为 120 mm"

        # 真过未改动 v1 validate_spec：0 错、不阻塞
        assert structural == []
        assert sem.ok is True
        assert sem.blocks_codegen is False
        assert len(sem.errors) == 0

        # dropped_v2_fields 留痕齐全（v2 估算元数据未被静默丢弃）
        assert len(dropped) > 0
        for f in ("confidence", "estimated", "evidence_ref", "estimate_note"):
            assert f in dropped_fields, f"dropped_v2_fields missing field {f}"
        assert "$.input_mode" in dropped_paths
        assert "$.evidence" in dropped_paths
        assert any(p.startswith("$.parameters[length].") and p.endswith(".confidence") for p in dropped_paths)

        # 用户澄清留痕 + 图生估算溯源都在 v1 assumptions 中，且保留原估算 confidence=0.45
        assert "[用户澄清 r2]" in assumptions_text
        assert "图生估算溯源" in assumptions_text
        assert "confidence=0.45" in assumptions_text
        assert "确认，改为 120 mm" in assumptions_text

        # 交叉核对：仓库自带的两轮会话 API 得到一致结果与完整 audit_log
        session = run_mock_clarification_session(
            v2_blurred,
            [("length", "差不多 100 吧"), ("length", "确认，改为 120 mm")],
        )
        assert session.rounds == 2
        assert [e.outcome for e in session.audit_log] == ["ambiguous_blocked", "confirmed"]
        assert session.downgrade_result.status == "downgraded"
        assert _param(session.downgrade_result.v1_spec, "length")["value"] == 120


# --------------------------------------------------------------------------- #
# Step 4 — build123d 0.15.0 真实建模（STEP + STL）
# --------------------------------------------------------------------------- #
def test_step4_build123d_model_step_stl(step4_run, step3_v1_spec: dict[str, Any], step3_round):
    v1 = step3_v1_spec
    build = step4_run.build
    step_path = build.get("step_path")
    stl_path = build.get("stl_path")
    step_exists = bool(step_path) and Path(step_path).is_file()
    stl_exists = bool(stl_path) and Path(stl_path).is_file()
    step_size = Path(step_path).stat().st_size if step_exists else 0
    stl_size = Path(stl_path).stat().st_size if stl_exists else 0
    step_head = Path(step_path).read_bytes()[:64].lstrip(b"\xef\xbb\xbf \t\r\n") if step_exists else b""
    m = step4_run.measurement or {}

    # 解析体积：120×60×8 板 - 4×Ø6 通孔 - 四角 R5 圆角
    L, W, T, d, r = EXPECTED_LENGTH, EXPECTED_WIDTH, EXPECTED_THICKNESS, 6.0, 5.0
    analytic_volume = L * W * T - 4.0 * math.pi * (d / 2.0) ** 2 * T - (4.0 - math.pi) * r**2 * T

    metrics = {
        "passed": step4_run.passed,
        "build_ok": build.get("ok"),
        "input_length": _param(v1, "length")["value"],
        "step_path": str(step_path),
        "step_bytes": step_size,
        "stl_path": str(stl_path),
        "stl_bytes": stl_size,
        "solid_count": m.get("solid_count"),
        "shape_valid": m.get("shape_valid"),
        "shells_manifold": m.get("shells_manifold"),
        "volume_mm3": _r(m.get("volume", 0.0)),
        "analytic_volume_mm3": _r(analytic_volume),
        "bbox_size": [_r(v) for v in (m.get("bbox_size") or [])],
        "llm_calls": step4_run.llm_calls,
    }
    with e2e_step(4, "build123d 0.15.0 真实建模（STEP + STL）", metrics):
        # 用的必须是 Step 3 澄清后的 v1 spec（length=120）
        assert _param(v1, "length")["value"] == 120
        assert step3_round.downgrade_result.status == "downgraded"

        assert step4_run.llm_calls == 0
        assert build.get("ok") is True, f"build failed: {build.get('error_code')} {build.get('message')}"
        assert step4_run.passed is True, f"gate failures: {step4_run.gate_fail_ids()}"
        assert step_exists and step_size > 0
        assert step_head.startswith(b"ISO-10303-21;"), "STEP header invalid"
        assert stl_exists and stl_size > 0

        # 实体有效 / volume > 0 / is_manifold —— 严禁 is_closed（1D 属性，不用于实体）
        assert m.get("solid_count") == 1
        assert m.get("shape_valid") is True
        assert m.get("shells_manifold") is True
        assert m.get("volume", 0.0) > 0.0
        assert abs(float(m["volume"]) - analytic_volume) <= 0.01
        # STL 网格水密 + 绕序一致
        stl_details = (step4_run.stl_validation or {}).get("details", {})
        assert stl_details.get("watertight") is True
        assert stl_details.get("winding_consistent") is True


# --------------------------------------------------------------------------- #
# Step 5 — 自检校验（C1–C5）
# --------------------------------------------------------------------------- #
def test_step5_checks_c1_to_c4_and_bbox_120mm(step5_validation):
    checks = step5_validation["checks"]
    by_id = step5_validation["checks_by_id"]
    m = step5_validation["measurement"]
    bbox = [float(v) for v in m.bbox_size]
    long_edge = max(bbox)
    all_pass = all_gates_pass(checks)

    metrics = {
        "gate_status": {c.id: c.status for c in checks if c.severity == "gate"},
        "warning_status": {c.id: c.status for c in checks if c.severity == "warning"},
        "all_gates_pass": all_pass,
        "bbox_size": [_r(v) for v in bbox],
        "long_edge_mm": _r(long_edge),
        "c3_max_delta_mm": _r(by_id["C3"].details.get("max_delta") or 0.0),
        "c2_rel_error": (by_id["C2"].actual.get("volume_check") or {}).get("rel_error"),
        "holes_count": len(m.holes),
    }
    with e2e_step(5, "自检校验 C1–C5（硬门禁 C1–C4 PASS）", metrics):
        # 硬门禁 C1–C4 必须全部 PASS（真实校验器输出）
        for cid in ("C1", "C2", "C3", "C4"):
            assert cid in by_id, f"missing check {cid}"
            assert by_id[cid].severity == "gate"
            assert by_id[cid].status == "pass", f"{cid} failed: {by_id[cid].message}"
        # C5 声明壁厚：本 spec 未声明 wall_thickness → not_applicable（不是 fail）
        assert by_id["C5"].status == "not_applicable"
        assert all_pass is True

        # C1 证据：STEP 重读有效/流形/体积>0/STL 水密
        c1 = by_id["C1"].actual
        assert c1["is_valid"] is True
        assert c1["is_manifold"] is True
        assert c1["volume"] > 0
        assert c1["stl_ok"] is True

        # 包围盒长边 = 120.0 mm（误差 ≤ 0.01 mm），其他轴仍 60 / 8
        assert abs(long_edge - EXPECTED_LENGTH) <= 0.01, f"long edge {long_edge} != 120.0"
        assert abs(bbox[0] - EXPECTED_LENGTH) <= 0.01
        assert abs(bbox[1] - EXPECTED_WIDTH) <= 0.01
        assert abs(bbox[2] - EXPECTED_THICKNESS) <= 0.01
        assert by_id["C3"].details["max_delta"] <= 0.01

        # C4：4 个 Ø6 通孔（merged 圆柱面）全部匹配，0 mismatch
        assert len(m.holes) == 4
        assert by_id["C4"].details["mismatches"] == []
        assert all(abs(h["diameter"] - 6.0) <= 0.01 for h in m.holes)


# --------------------------------------------------------------------------- #
# Step 6 — 工程图 DXF（DIMENSION + HATCH 读回）
# --------------------------------------------------------------------------- #
def test_step6_dxf_dimension_and_hatch_readback(step6_drawing):
    dxf_path = Path(step6_drawing.files["dxf"])
    assert dxf_path.is_file() and dxf_path.stat().st_size > 0

    doc = ezdxf.readfile(str(dxf_path))
    msp = doc.modelspace()

    dims = list(msp.query("DIMENSION"))
    dim_measurements = [float(d.get_measurement()) for d in dims]
    length_dim_ok = any(abs(v - EXPECTED_LENGTH) <= 0.001 for v in dim_measurements)

    hatches = list(msp.query("HATCH"))
    h = hatches[0] if len(hatches) == 1 else None
    hatch_angle = float(h.pattern.lines[0].angle) if h is not None and h.pattern.lines else None
    hatch_pitch = (
        float(h.pattern.lines[0].offset.magnitude) if h is not None and h.pattern.lines else None
    )
    summary = summarize_dxf(dxf_path)
    hatch_info = summary["hatches"][0] if len(summary["hatches"]) == 1 else {}
    text_count = len(list(msp.query("TEXT")))
    mtext_count = len(list(msp.query("MTEXT")))

    metrics = {
        "dxf_path": str(dxf_path),
        "dxf_bytes": dxf_path.stat().st_size,
        "dimension_count": len(dims),
        "dimension_measurements": [_r(v) for v in dim_measurements],
        "contains_length_120": length_dim_ok,
        "hatch_count": len(hatches),
        "hatch_layer": str(h.dxf.layer) if h is not None else None,
        "hatch_pattern_name": str(h.dxf.pattern_name) if h is not None else None,
        "hatch_pattern_angle": _r(hatch_angle) if hatch_angle is not None else None,
        "hatch_pitch_mm": _r(hatch_pitch, 4) if hatch_pitch is not None else None,
        "hatch_net_area_mm2": _r(hatch_info.get("area", 0.0)),
        "text_count": text_count,
        "mtext_count": mtext_count,
    }
    with e2e_step(6, "工程图 DXF（DIMENSION + HATCH 读回）", metrics):
        # DIMENSION ≥ 5，且包含澄清后的总长 120.0000 mm（误差 ≤ 0.001 mm）
        assert len(dims) >= 5
        assert length_dim_ok, f"no DIMENSION measures 120.0 mm; got {dim_measurements}"
        length_dim = min(dims, key=lambda d: abs(float(d.get_measurement()) - EXPECTED_LENGTH))
        assert abs(float(length_dim.get_measurement()) - EXPECTED_LENGTH) <= 0.001
        assert length_dim.dxf.layer == "DIMENSIONS"
        assert length_dim.dxf.get("geometry") and dxf_has_text(doc, length_dim, "120")

        # HATCH == 1：layer HATCH / ANSI31 / 45° / 3.175 mm ISO 节距 / 净面积 480.0 mm²
        assert len(hatches) == 1
        assert h.dxf.layer == "HATCH"
        assert h.dxf.pattern_name == "ANSI31"
        assert h.pattern is not None and len(h.pattern.lines) >= 1
        assert hatch_angle == pytest.approx(45.0)
        assert hatch_pitch == pytest.approx(3.175, abs=0.01)
        assert int(h.dxf.solid_fill) == 0
        # 净面积读回（ezdxf boundary flattening）== 60 × 8 = 480.0 mm²
        assert len(summary["hatches"]) == 1
        assert hatch_info.get("layer") == "HATCH"
        assert hatch_info.get("pattern_name") == "ANSI31"
        assert hatch_info.get("area") == pytest.approx(EXPECTED_HATCH_AREA, abs=0.01)
        # 截面 bbox 60 × 8
        hb = hatch_info.get("bbox") or []
        assert len(hb) == 4
        assert (hb[2] - hb[0]) == pytest.approx(EXPECTED_WIDTH, abs=0.01)
        assert (hb[3] - hb[1]) == pytest.approx(EXPECTED_THICKNESS, abs=0.01)

        # TEXT ≥ 7 + MTEXT ≥ 1
        assert text_count >= 7
        assert mtext_count >= 1


def dxf_has_text(doc, dim, needle: str) -> bool:
    """True when the rendered dimension geometry block contains ``needle``."""
    blk_name = dim.dxf.get("geometry")
    blk = doc.blocks.get(blk_name) if blk_name else None
    if blk is None:
        return False
    for e in blk:
        if e.dxftype() == "MTEXT" and needle in str(e.plain_text()):
            return True
        if e.dxftype() == "TEXT" and needle in str(e.dxf.text):
            return True
    return False


# --------------------------------------------------------------------------- #
# Step 7 — 静态 GLB 节点清单
# --------------------------------------------------------------------------- #
def test_step7_static_glb_node_manifest(step7_glb):
    gltf = step7_glb["gltf"]
    glb_bytes = step7_glb["bytes"]
    nodes = gltf.get("nodes", [])
    node_names = [n.get("name") for n in nodes]
    animations = gltf.get("animations", [])
    target_matches = [i for i, n in enumerate(nodes) if n.get("name") == GLB_TARGET_NODE]
    scenes = gltf.get("scenes", [])
    root_nodes = [idx for s in scenes for idx in s.get("nodes", [])]

    metrics = {
        "glb_path": str(step7_glb["path"]),
        "glb_bytes": glb_bytes,
        "node_count": len(nodes),
        "node_names": node_names,
        "target_node": GLB_TARGET_NODE,
        "target_matches": len(target_matches),
        "duplicate_node_names": sorted({n for n in node_names if node_names.count(n) > 1}),
        "animations_count": len(animations),
        "mesh_count": len(gltf.get("meshes", [])),
        "scene_root_nodes": root_nodes,
    }
    with e2e_step(7, "静态 GLB 节点清单（JSON chunk 读回）", metrics):
        # 字节数 > 1 KB
        assert glb_bytes > 1024
        # 静态一次导出：animations == []
        assert animations == []
        # 节点清单包含精确唯一目标 node.name，且无任何重复名字冲突
        assert len(target_matches) == 1, f"expected exactly 1 node {GLB_TARGET_NODE!r}, got {len(target_matches)}"
        assert len(node_names) == len(set(node_names)), f"duplicate node names: {node_names}"
        assert nodes[target_matches[0]].get("mesh") is not None
        # 该节点被场景挂载（可作为根节点遍历到）
        assert target_matches[0] in root_nodes
