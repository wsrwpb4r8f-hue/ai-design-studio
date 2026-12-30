"""Deterministic PartSpec → sandbox → STEP/STL → measure → C1-C5 pipeline (0 LLM).

This is the M1 closed loop without any LLM:

    PartSpec (validated) -> params -> sandboxed script build -> STEP/STL
    -> B-rep measurement -> C1-C5 hard gates (+ C5-approx warning)
    -> parameter edit (write part spec) -> deterministic recompute (0 LLM calls)

Reference parts P01/P02/P03 in tests/parts are hand-written regression fixtures
for THIS deterministic pipeline — they are NOT an LLM benchmark score.
"""

from __future__ import annotations

import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ais.checks.assertions import all_gates_pass, gate_failures, run_checks
from ais.engines.base import BuildResult, CheckResult, MeasurementReport, ValidationReport
from ais.engines.build123d_adapter import Build123dAdapter
from ais.sandbox.base import SandboxConfig
from ais.spec import (
    SpecGateError,
    SpecValidationError,
    apply_parameter_edits,
    parameter_values,
    validate_spec,
)


@dataclass
class PartRunResult:
    spec: dict[str, Any]
    params: dict[str, Any]
    artifact_dir: str
    passed: bool
    llm_calls: int = 0
    build: dict[str, Any] = field(default_factory=dict)
    step_validation: dict[str, Any] | None = None
    stl_validation: dict[str, Any] | None = None
    measurement: dict[str, Any] | None = None
    checks: list[dict[str, Any]] = field(default_factory=list)
    edits_applied: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def gate_fail_ids(self) -> list[str]:
        return [c["id"] for c in self.checks if c.get("severity") == "gate" and c.get("status") == "fail"]


def _gate_check_spec(spec: dict[str, Any]) -> None:
    structural, sem = validate_spec(spec)
    if structural:
        raise SpecValidationError("PartSpec failed structural validation: " + structural[0], structural, sem)
    if not sem.ok:
        raise SpecValidationError("PartSpec failed semantic validation: " + str(sem.errors[0]), structural, sem)
    if sem.blocks_codegen:
        raise SpecGateError("PartSpec blocks code generation: unconfirmed critical ai_default parameter(s)")


def run_part(
    spec: dict[str, Any],
    script: str,
    *,
    params: dict[str, Any] | None = None,
    artifact_dir: str | Path | None = None,
    sandbox_config: SandboxConfig | None = None,
    adapter: Build123dAdapter | None = None,
    analytic_volume: float | None = None,
) -> PartRunResult:
    """Validate spec -> run script in sandbox -> measure STEP -> run C1-C5."""
    _gate_check_spec(spec)
    adapter = adapter or Build123dAdapter(sandbox_config)
    adir = str(artifact_dir) if artifact_dir else tempfile.mkdtemp(prefix="ais-artifacts-")
    p = dict(params) if params is not None else parameter_values(spec)

    build: BuildResult = adapter.build(script, p, adir)
    base = PartRunResult(
        spec=spec,
        params=p,
        artifact_dir=adir,
        passed=False,
        llm_calls=0,
        build={
            "ok": build.ok,
            "error_code": build.error_code,
            "message": build.message,
            "traceback_excerpt": build.traceback_excerpt,
            "model_volume": build.model_volume,
            "model_bbox_size": build.model_bbox_size,
            "duration_s": build.duration_s,
            "step_path": build.step_path,
            "stl_path": build.stl_path,
        },
    )
    if not build.ok or not build.step_path or not build.stl_path:
        return base

    step_val = adapter.validate(build.step_path, "step")
    stl_val = adapter.validate(build.stl_path, "stl")
    measurement: MeasurementReport = adapter.measure(build.step_path)
    checks: list[CheckResult] = run_checks(
        spec,
        measurement,
        stl_path=build.stl_path,
        stl_validation=stl_val,
        model_volume=build.model_volume,
        analytic_volume_override=analytic_volume,
    )
    base.step_validation = step_val.to_dict()
    base.stl_validation = stl_val.to_dict()
    base.measurement = measurement.to_dict()
    base.checks = [c.to_dict() for c in checks]
    base.passed = bool(step_val.ok and all_gates_pass(checks))
    return base


def recompute_with_edits(
    spec: dict[str, Any],
    script: str,
    edits: dict[str, float | int],
    *,
    artifact_dir: str | Path | None = None,
    sandbox_config: SandboxConfig | None = None,
    adapter: Build123dAdapter | None = None,
    analytic_volume: float | None = None,
) -> PartRunResult:
    """Write edits back into PartSpec, validate range/interference, recompute (0 LLM)."""
    new_spec = apply_parameter_edits(spec, edits)
    res = run_part(
        new_spec,
        script,
        params=parameter_values(new_spec),
        artifact_dir=artifact_dir,
        sandbox_config=sandbox_config,
        adapter=adapter,
        analytic_volume=analytic_volume,
    )
    res.edits_applied = dict(edits)
    return res


def summarize_gate_failures(result: PartRunResult) -> list[dict[str, Any]]:
    return [c for c in result.checks if c.get("severity") == "gate" and c.get("status") == "fail"]


__all__ = [
    "PartRunResult",
    "gate_failures",
    "all_gates_pass",
    "recompute_with_edits",
    "run_part",
    "summarize_gate_failures",
]
