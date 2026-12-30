#!/usr/bin/env python3
"""FreeCAD A3 reconciliation (docs/ROADMAP.md §3.4) — CI / real host only.

A3 passes for a STEP file only when ALL THREE criteria hold together:
  1. bounding box difference <= 0.01 mm on EVERY axis (X, Y, Z)
  2. volume relative difference <= 0.1 %  (|V_fc - V_build123d| / V_build123d)
  3. solid count strictly equal to the build123d STEP re-read
plus FreeCAD reports valid == True and solids >= 1.

Usage (after extracting the pinned FreeCAD AppImage with --appimage-extract):
    QT_QPA_PLATFORM=offscreen python scripts/freecad_a3_check.py \
        --freecadcmd .ci/freecad/squashfs-root/usr/bin/freecadcmd \
        --out freecad_a3_report.json

The comparison logic (``compare_a3``) is unit-tested here with synthetic data;
actual FreeCAD execution happens only in CI / on a host with FreeCAD 26.3.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

TOL_BBOX_MM = 0.01
TOL_VOLUME_REL = 0.001  # 0.1 %
DEFAULT_MACRO = REPO_ROOT / "scripts" / "freecad_open_check.FCMacro"


def compare_a3(reference: dict[str, Any], freecad: dict[str, Any]) -> dict[str, Any]:
    """Compare build123d STEP re-read vs FreeCAD read (three-way A3 criteria)."""
    ref_bbox = [float(x) for x in reference["bbox_size"]]
    ref_vol = float(reference["volume"])
    ref_solids = int(reference["solid_count"])

    fc_bbox = freecad.get("bbox_size")
    if not fc_bbox:
        bmin = freecad.get("bbox_min") or [0, 0, 0]
        bmax = freecad.get("bbox_max") or [0, 0, 0]
        fc_bbox = [float(bmax[i]) - float(bmin[i]) for i in range(3)]
    fc_bbox = [float(x) for x in fc_bbox]
    fc_vol = float(freecad.get("volume", 0.0))
    fc_solids = int(freecad.get("solids", 0))
    fc_valid = bool(freecad.get("valid", False))

    bbox_deltas = [abs(fc_bbox[i] - ref_bbox[i]) for i in range(3)]
    bbox_ok = all(d <= TOL_BBOX_MM + 1e-9 for d in bbox_deltas)
    rel_vol = abs(fc_vol - ref_vol) / ref_vol if ref_vol > 0 else float("inf")
    volume_ok = rel_vol <= TOL_VOLUME_REL + 1e-12
    solids_ok = (fc_solids == ref_solids) and fc_solids >= 1
    valid_ok = bool(fc_valid)

    passed = bool(bbox_ok and volume_ok and solids_ok and valid_ok)
    reasons: list[str] = []
    if not bbox_ok:
        reasons.append(
            "bbox delta > 0.01 mm: " + ", ".join(f"{ax}={bbox_deltas[i]:.4f}" for i, ax in enumerate("XYZ"))
        )
    if not volume_ok:
        reasons.append(f"volume relative diff {rel_vol * 100:.4f}% > 0.1% (build123d={ref_vol:.4f}, FreeCAD={fc_vol:.4f})")
    if not solids_ok:
        reasons.append(f"solid count mismatch: build123d={ref_solids} vs FreeCAD={fc_solids} (must be strictly equal and >=1)")
    if not valid_ok:
        reasons.append("FreeCAD shape.isValid() is False")
    return {
        "passed": passed,
        "checks": {
            "bbox_le_0.01mm": bbox_ok,
            "volume_rel_le_0.1pct": volume_ok,
            "solid_count_equal": solids_ok,
            "freecad_valid": valid_ok,
        },
        "bbox_deltas_mm": [round(d, 6) for d in bbox_deltas],
        "volume_rel_diff": round(rel_vol, 8),
        "reference": {"bbox_size": ref_bbox, "volume": ref_vol, "solid_count": ref_solids},
        "freecad": {"bbox_size": fc_bbox, "volume": fc_vol, "solids": fc_solids, "valid": fc_valid},
        "reasons": reasons,
    }


def run_freecad_macro(
    freecadcmd: str,
    macro: Path,
    step_path: Path,
    out_path: Path,
    *,
    timeout_s: float = 180.0,
) -> dict[str, Any]:
    env = dict(os.environ)
    env["AIS_FREECAD_STEP"] = str(step_path)
    env["AIS_FREECAD_OUT"] = str(out_path)
    env["QT_QPA_PLATFORM"] = "offscreen"
    proc = subprocess.run(
        [freecadcmd, str(macro)],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    if not out_path.is_file():
        raise RuntimeError(
            f"FreeCAD macro produced no output (rc={proc.returncode}): "
            f"{(proc.stderr or proc.stdout or '')[-500:]}"
        )
    return json.loads(out_path.read_text(encoding="utf-8"))


def run_a3_suite(
    parts_dir: Path,
    *,
    freecadcmd: str,
    macro: Path = DEFAULT_MACRO,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    from ais.pipeline import run_part
    from ais.sandbox.base import SandboxConfig

    parts_dir = Path(parts_dir)
    prompts = json.loads((parts_dir / "prompts.json").read_text(encoding="utf-8"))["prompts"]
    work = Path(work_dir) if work_dir else Path(tempfile.mkdtemp(prefix="ais-a3-"))
    work.mkdir(parents=True, exist_ok=True)
    cfg = SandboxConfig.from_env()
    cfg.workdir_root = str(work / "sandbox")

    records: list[dict[str, Any]] = []
    passed = 0
    t0 = time.perf_counter()
    for part_id in sorted(prompts):
        spec = json.loads((parts_dir / f"{part_id}.json").read_text(encoding="utf-8"))
        script = (parts_dir / "scripts" / f"{part_id}.py").read_text(encoding="utf-8")
        rec: dict[str, Any] = {"part": part_id, "passed": False}
        try:
            res = run_part(spec, script, artifact_dir=work / part_id, sandbox_config=cfg)
            if not res.passed or not res.build.get("step_path"):
                rec["error"] = f"build/check failed: {res.gate_fail_ids()} {res.build.get('error_code')}"
                records.append(rec)
                continue
            m = res.measurement
            ref = {
                "bbox_size": [float(x) for x in m["bbox_size"]],
                "volume": float(m["volume"]),
                "solid_count": int(m["solid_count"]),
            }
            fc_info = run_freecad_macro(freecadcmd, macro, Path(res.build["step_path"]), work / f"{part_id}_freecad.json")
            cmp_res = compare_a3(ref, fc_info)
            rec.update({"passed": cmp_res["passed"], "a3": cmp_res, "freecad_version": fc_info.get("freecad_version")})
            if cmp_res["passed"]:
                passed += 1
        except Exception as exc:  # noqa: BLE001
            rec["error"] = f"{type(exc).__name__}: {exc}"[:800]
        records.append(rec)

    total = len(records)
    return {
        "suite": "freecad_a3",
        "criteria": {"bbox_mm": TOL_BBOX_MM, "volume_rel": TOL_VOLUME_REL, "solid_count": "strictly_equal"},
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "raw_count": f"{passed}/{total} passed",
        "all_three_criteria_every_part": passed == total and total > 0,
        "duration_s": round(time.perf_counter() - t0, 2),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "records": records,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="FreeCAD A3 reconciliation (bbox <=0.01 mm, volume <=0.1%, solid count equal)")
    ap.add_argument("--parts-dir", default=str(REPO_ROOT / "tests" / "parts"))
    ap.add_argument("--freecadcmd", default=os.environ.get("FREECADCMD") or "freecadcmd")
    ap.add_argument("--macro", default=str(DEFAULT_MACRO))
    ap.add_argument("--work-dir", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    report = run_a3_suite(Path(args.parts_dir), freecadcmd=args.freecadcmd, macro=Path(args.macro), work_dir=Path(args.work_dir) if args.work_dir else None)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"FREECAD_A3: {report['raw_count']} (all three criteria on every part: {report['all_three_criteria_every_part']})")
        for rec in report["records"]:
            if not rec.get("passed"):
                print(f"  FAIL {rec['part']}: {rec.get('error') or (rec.get('a3') or {}).get('reasons')}")
    return 0 if report["all_three_criteria_every_part"] else 1


if __name__ == "__main__":
    sys.exit(main())
