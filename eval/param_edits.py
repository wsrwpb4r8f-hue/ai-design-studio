#!/usr/bin/env python3
"""Deterministic 0-LLM parameter-edit scoring suite (docs/ROADMAP.md §3.6).

Every group edits the PartSpec (written back through ``apply_parameter_edits``,
which re-runs structural + S1-S12 semantic validation BEFORE the sandbox), then
recomputes deterministically through the sandbox -> build123d -> STEP/STL ->
B-rep measure -> C1-C5 hard gates path. **0 LLM calls** — this module never
constructs an LLM client and the pytest wrapper additionally monkeypatches
``LLMClient.chat`` / ``generate_json`` to raise if anything tries to call out.

Scoring is reported as raw counts (e.g. ``20/20 passed``), never only a
percentage, and is scored SEPARATELY from the LLM first-pass / post-repair rates.

Standalone usage:
    python eval/param_edits.py --parts-dir tests/parts [--out report.json]
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.pipeline import recompute_with_edits  # noqa: E402
from ais.sandbox.base import SandboxConfig  # noqa: E402
from ais.spec import SpecValidationError  # noqa: E402

TOL_LINEAR_MM = 0.01


def _max_delta(checks: list[dict[str, Any]]) -> float | None:
    """Worst key-dimension deviation recorded by the hard gates (C3/C4/C5)."""
    deltas: list[float] = []
    for c in checks:
        if c.get("severity") != "gate":
            continue
        details = c.get("details") or {}
        if isinstance(details.get("max_delta"), (int, float)):
            deltas.append(float(details["max_delta"]))
        if c.get("id") == "C5" and c.get("status") == "pass":
            if isinstance(c.get("expected"), (int, float)) and isinstance(c.get("actual"), (int, float)):
                deltas.append(abs(float(c["actual"]) - float(c["expected"])))
    return max(deltas) if deltas else None


def _measurement_digest(result: Any) -> dict[str, Any]:
    m = result.measurement or {}
    holes = []
    for h in m.get("holes") or []:
        item = {"diameter": round(float(h["diameter"]), 4), "center": [round(float(x), 4) for x in h.get("center", [])]}
        if h.get("counterbore"):
            item["counterbore"] = {
                "diameter": round(float(h["counterbore"]["diameter"]), 4),
                "depth": round(float(h["counterbore"]["depth"]), 4),
            }
        holes.append(item)
    return {
        "bbox_size": [round(float(x), 4) for x in (m.get("bbox_size") or [])],
        "volume": round(float(m["volume"]), 4) if m.get("volume") is not None else None,
        "solid_count": m.get("solid_count"),
        "holes": holes,
    }


def run_param_edit_suite(
    parts_dir: str | Path,
    edits_file: str | Path | None = None,
    *,
    sandbox_config: SandboxConfig | None = None,
    artifact_root: str | Path | None = None,
    adapter: Any | None = None,
) -> dict[str, Any]:
    """Run every parameter-edit group in ``param_edits.json`` (raw-count report)."""
    parts_dir = Path(parts_dir)
    edits_path = Path(edits_file) if edits_file else parts_dir / "param_edits.json"
    doc = json.loads(edits_path.read_text(encoding="utf-8"))
    parts_map: dict[str, list[dict[str, Any]]] = doc.get("parts") or {}

    cfg = sandbox_config
    tmp_root: str | None = None
    if artifact_root is None:
        tmp_root = tempfile.mkdtemp(prefix="ais-param-edits-")
        artifact_root = Path(tmp_root) / "artifacts"
    if cfg is None:
        cfg = SandboxConfig.from_env()
    if not cfg.workdir_root:
        from dataclasses import replace

        root = Path(tmp_root or tempfile.mkdtemp(prefix="ais-param-edits-")) / "work"
        cfg = replace(cfg, workdir_root=str(root))
    art_root = Path(artifact_root)
    art_root.mkdir(parents=True, exist_ok=True)

    groups: list[dict[str, Any]] = []
    passed = 0
    total = 0
    llm_calls = 0
    t_start = time.perf_counter()

    for part_id, edit_groups in parts_map.items():
        spec_path = parts_dir / f"{part_id}.json"
        script_path = parts_dir / "scripts" / f"{part_id}.py"
        if not spec_path.exists() or not script_path.exists():
            for g in edit_groups:
                total += 1
                groups.append(
                    {
                        "id": g.get("id"),
                        "part": part_id,
                        "label": g.get("label"),
                        "category": g.get("category"),
                        "edits": g.get("edits"),
                        "passed": False,
                        "error_code": "PART_FIXTURE_MISSING",
                        "error": f"missing {spec_path.name} or scripts/{script_path.name}",
                    }
                )
            continue
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        script = script_path.read_text(encoding="utf-8")

        for g in edit_groups:
            total += 1
            edits = dict(g.get("edits") or {})
            t0 = time.perf_counter()
            rec: dict[str, Any] = {
                "id": g.get("id"),
                "part": part_id,
                "label": g.get("label"),
                "category": g.get("category"),
                "edits": edits,
                "passed": False,
            }
            adir = None
            if art_root is not None:
                adir = art_root / str(g.get("id") or f"{part_id}-{total}")
            try:
                res = recompute_with_edits(
                    spec,
                    script,
                    edits,
                    artifact_dir=adir,
                    sandbox_config=cfg,
                    adapter=adapter,
                )
            except SpecValidationError as exc:
                rec.update(
                    {
                        "passed": False,
                        "error_code": exc.error_codes[0] if exc.error_codes else "SPEC_EDIT_REJECTED",
                        "error": str(exc)[:500],
                        "duration_s": round(time.perf_counter() - t0, 3),
                    }
                )
                groups.append(rec)
                continue
            except Exception as exc:  # noqa: BLE001 - report, never abort the whole suite
                rec.update(
                    {
                        "passed": False,
                        "error_code": "PARAM_EDIT_EXCEPTION",
                        "error": f"{type(exc).__name__}: {exc}"[:500],
                        "duration_s": round(time.perf_counter() - t0, 3),
                    }
                )
                groups.append(rec)
                continue

            llm_calls += int(res.llm_calls or 0)
            gate_fail_ids = res.gate_fail_ids()
            ok = bool(res.passed) and int(res.llm_calls or 0) == 0
            if ok:
                passed += 1
            rec.update(
                {
                    "passed": ok,
                    "llm_calls": int(res.llm_calls or 0),
                    "gate_fail_ids": gate_fail_ids,
                    "max_delta_mm": _max_delta(res.checks),
                    "measurement": _measurement_digest(res),
                    "checks": {c["id"]: c["status"] for c in res.checks},
                    "duration_s": round(time.perf_counter() - t0, 3),
                }
            )
            if not ok:
                rec["build_error"] = res.build.get("error_code")
                rec["build_message"] = (res.build.get("message") or "")[:500]
                rec["failure_details"] = [
                    {"id": c["id"], "message": c.get("message", "")[:500]}
                    for c in res.checks
                    if c.get("severity") == "gate" and c.get("status") == "fail"
                ]
            groups.append(rec)

    counts = {pid: len(v) for pid, v in parts_map.items()}
    report: dict[str, Any] = {
        "suite": "param_edits",
        "version": doc.get("version"),
        "deterministic": True,
        "uses_llm": False,
        "llm_calls": llm_calls,
        "tolerance_mm": TOL_LINEAR_MM,
        "parts_covered": len(parts_map),
        "groups_per_part": counts,
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "raw_count": f"{passed}/{total} passed",
        "percent": (round(100.0 * passed / total, 2) if total else 0.0),
        "duration_s": round(time.perf_counter() - t_start, 2),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "note": "Deterministic 0-LLM parameter-edit scoring (scored separately from LLM first-pass/post-repair rates). NOT an LLM benchmark score.",
        "groups": groups,
    }
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic 0-LLM parameter-edit suite (raw counts)")
    ap.add_argument("--parts-dir", default=str(REPO_ROOT / "tests" / "parts"))
    ap.add_argument("--edits-file", default=None)
    ap.add_argument("--out", default=None, help="write the full JSON report to this path")
    ap.add_argument("--json", action="store_true", help="also print the full JSON report to stdout")
    args = ap.parse_args(argv)

    report = run_param_edit_suite(args.parts_dir, args.edits_file)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"PARAM_EDIT_SUITE: {report['raw_count']} "
            f"({report['failed']} failed, {report['parts_covered']} parts, "
            f"{report['total']} groups, llm_calls={report['llm_calls']}, "
            f"tol={report['tolerance_mm']} mm, {report['duration_s']} s)"
        )
        for g in report["groups"]:
            if not g.get("passed"):
                print(f"  FAIL {g['id']} {g.get('label')} -> {g.get('error_code') or g.get('gate_fail_ids')}")
    return 0 if report["failed"] == 0 and report["total"] > 0 and report["llm_calls"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
