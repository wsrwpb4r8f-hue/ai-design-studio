#!/usr/bin/env python3
"""Build the standalone, 100% offline Web UI v2 honest-pipeline demo bundle.

What this script does (0 LLM calls, 0 network):

1. Reads the *scoring-side* public drawing artefacts already produced today:
     - predictions-repacked-evref-adapted.json   (VLM prediction records, L1/L2 source)
     - l3-e2e-report-2026-12-31.json             (L3 report: ready 6/10, build 6/6, open_questions)
     - gemini-eval-report-repacked-evref-*.json  (L1 67/67 · 0 幻觉; L2 10/10; safe_gate N/A 0/0)
     - safe-gate-predictions.json                (independent 2 e2e stress drawings)
     - manifest_public_images.json               (image ids / bytes / sha256 — no ground truth)
   It NEVER reads ``ground_truth_dims.json`` (that file is scoring-side only).

2. For each prediction record it re-runs the deterministic L1→L3 mapping
   (``ais.pipeline.drawing_to_spec.map_prediction_record``) and, for every
   ``ready=true`` part, rebuilds the part for real inside the build123d 0.15
   sandbox via the untouched ``scripts/l3_drawing_e2e.py`` generator +
   ``ais.pipeline.run_part``.  It then converts the real ``part.stl`` (binary
   STL written by build123d) into a compact indexed mesh JSON — no placeholder
   boxes are ever drawn.

3. Assembles a self-contained static bundle:
       index.html · app.js · styles.css
       data/demo-data.json · data/meshes/<id>.json (6)
       assets/pub-dwg-01..10.png · assets/safe-gate-01/02.png
       vendor/three/{three.module.js,three.core.js,addons/controls/OrbitControls.js,LICENSE}
       vendor/VENDOR_MANIFEST.json · MANIFEST.json · README.md

4. Verifies the fresh sandbox build against the published l3-e2e report
   (ready flag, open_questions verbatim, derived_items, gates, bbox, volume,
   solid_count) and fails loudly on any mismatch.

Usage:
    .venv/bin/python scripts/build_webui_v2_demo.py \\
        --fixtures-dir /workspace/downloads/public-drawing-fixtures-2026-12-31 \\
        --out /workspace/downloads/ais-web-ui-v2-demo
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import importlib.util
import json
import math
import shutil
import struct
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np  # noqa: E402

from ais.pipeline.drawing_to_spec import map_prediction_record  # noqa: E402
from ais.pipeline import clarification_session  # noqa: E402
from ais.pipeline import run_part  # noqa: E402
from ais.sandbox import SandboxConfig  # noqa: E402
from ais.spec import validate_spec  # noqa: E402

WEB_SRC = REPO_ROOT / "web" / "webui_v2_demo"
VENDOR_SRC = REPO_ROOT / "demos" / "phase2c_assembly" / "vendor"
L3_SCRIPT = REPO_ROOT / "scripts" / "l3_drawing_e2e.py"

DEFAULT_FIXTURES_DIR = Path("/workspace/downloads/public-drawing-fixtures-2026-12-31")
DEFAULT_OUT = Path("/workspace/downloads/ais-web-ui-v2-demo")

PREDICTIONS_NAME = "predictions-repacked-evref-adapted.json"
L3_REPORT_NAME = "l3-e2e-report-2026-12-31.json"
EVAL_REPORT_NAME = "gemini-eval-report-repacked-evref-2026-12-31.json"
SAFE_GATE_NAME = "safe-gate-predictions.json"
IMAGE_MANIFEST_NAME = "manifest_public_images.json"

SAFE_GATE_TITLES = {
    "safe-gate-01-blurry": "模糊压力图 · 全图不可读",
    "safe-gate-02-missing-dims": "缺尺寸压力图 · 两处标注为 ?",
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def load_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _load_l3_module():
    spec = importlib.util.spec_from_file_location("ais_l3_drawing_e2e", L3_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Binary STL -> compact indexed mesh (numpy, deterministic)
# ---------------------------------------------------------------------------
_STL_RECORD = np.dtype([("normal", "<3f4"), ("v", "<9f4"), ("attr", "<u2")])


def stl_to_indexed_mesh(stl_bytes: bytes, *, decimals: int = 4) -> dict[str, Any]:
    """Parse binary STL into a deduplicated indexed mesh (mm, float positions)."""
    if len(stl_bytes) < 84:
        raise ValueError("STL too short")
    n_tri = struct.unpack_from("<I", stl_bytes, 80)[0]
    expected = 84 + 50 * n_tri
    if len(stl_bytes) != expected:
        raise ValueError(f"binary STL size mismatch: got {len(stl_bytes)} bytes, expected {expected} for {n_tri} triangles")
    rec = np.frombuffer(stl_bytes, dtype=_STL_RECORD, count=n_tri, offset=84)
    verts = rec["v"].reshape(-1, 3).astype(np.float64)
    rounded = np.round(verts, decimals)
    uniq, inv = np.unique(rounded, axis=0, return_inverse=True)
    indices = inv.astype(np.int64).reshape(-1, 3)

    # signed volume (signed tetrahedron sum)
    v0 = uniq[indices[:, 0]]
    v1 = uniq[indices[:, 1]]
    v2 = uniq[indices[:, 2]]
    vol = float(np.einsum("ij,ij->i", v0, np.cross(v1, v2)).sum() / 6.0)
    bmin = uniq.min(axis=0)
    bmax = uniq.max(axis=0)

    positions: list[float] = []
    for x, y, z in uniq.tolist():
        positions.extend([round(float(x), decimals), round(float(y), decimals), round(float(z), decimals)])

    return {
        "triangles": int(n_tri),
        "vertices": int(len(uniq)),
        "positions": positions,
        "indices": [int(i) for i in indices.reshape(-1).tolist()],
        "mesh_volume_mm3": round(vol, 6),
        "mesh_bbox_min_mm": [round(float(v), 6) for v in bmin.tolist()],
        "mesh_bbox_max_mm": [round(float(v), 6) for v in bmax.tolist()],
        "mesh_bbox_mm": [round(float(v), 6) for v in (bmax - bmin).tolist()],
        "stl_bytes": len(stl_bytes),
    }


def mesh_watertight(stl_path: Path) -> bool | None:
    try:
        import trimesh  # repo venv dependency

        m = trimesh.load(str(stl_path), file_type="stl", force="mesh")
        return bool(m.is_watertight)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Per-part mesh rebuild from the real build123d sandbox
# ---------------------------------------------------------------------------
def rebuild_ready_part(
    image_id: str,
    spec_v1: Mapping[str, Any],
    report_entry: Mapping[str, Any],
    *,
    l3mod: Any,
    sandbox_config: SandboxConfig,
    scratch_root: Path,
) -> dict[str, Any]:
    """Run the untouched l3 generator + run_part for one ready part; check vs report."""
    script = l3mod.generate_build123d_script(spec_v1)
    script_sha = sha256_bytes(script.encode("utf-8"))
    if report_entry.get("script_sha256") and script_sha != report_entry["script_sha256"]:
        raise RuntimeError(
            f"{image_id}: regenerated build123d script sha256 {script_sha[:12]} != report {str(report_entry['script_sha256'])[:12]}"
        )

    adir = scratch_root / image_id
    adir.mkdir(parents=True, exist_ok=True)
    runres = run_part(spec_v1, script, artifact_dir=adir, sandbox_config=sandbox_config)
    if not runres.build.get("ok") or not runres.build.get("stl_path"):
        raise RuntimeError(f"{image_id}: fresh sandbox build failed: {runres.build.get('message')}")
    if not (runres.step_validation and runres.step_validation.get("ok")):
        raise RuntimeError(f"{image_id}: fresh STEP validation failed")

    stl_path = Path(runres.build["stl_path"])
    stl_bytes = stl_path.read_bytes()
    mesh = stl_to_indexed_mesh(stl_bytes)
    mesh["watertight"] = mesh_watertight(stl_path)
    mesh["stl_sha256"] = sha256_bytes(stl_bytes)

    m = runres.measurement or {}
    gates = {c.get("id"): c.get("status") for c in runres.checks}
    build_ok = bool(runres.build.get("ok"))
    step_ok = bool(runres.step_validation and runres.step_validation.get("ok"))
    gate_fail = [cid for cid in ("C1", "C2", "C3", "C4") if gates.get(cid) != "pass"]
    build_pass = bool(build_ok and step_ok and not gate_fail)
    bbox = [round(float(x), 6) for x in (m.get("bbox_size") or [])]
    volume = round(float(m["volume"]), 6) if m.get("volume") is not None else None

    # ---- cross-check against the published L3 e2e report (fail loud) ----
    problems: list[str] = []
    if build_pass != bool(report_entry.get("build_pass")):
        problems.append(f"build_pass fresh={build_pass} report={report_entry.get('build_pass')}")
    if report_entry.get("bbox") and bbox:
        if any(abs(a - b) > 1e-3 for a, b in zip(bbox, report_entry["bbox"])):
            problems.append(f"bbox fresh={bbox} report={report_entry['bbox']}")
    if report_entry.get("volume") is not None and volume is not None:
        if abs(volume - float(report_entry["volume"])) > 1e-3 * max(1.0, abs(float(report_entry["volume"]))):
            problems.append(f"volume fresh={volume} report={report_entry['volume']}")
    if m.get("solid_count") != report_entry.get("solid_count"):
        problems.append(f"solid_count fresh={m.get('solid_count')} report={report_entry.get('solid_count')}")
    if gates != (report_entry.get("gates") or {}):
        problems.append(f"gates fresh={gates} report={report_entry.get('gates')}")
    if problems:
        raise RuntimeError(f"{image_id}: fresh sandbox build disagrees with L3 report: " + "; ".join(problems))

    # mesh-volume sanity: faceted STL is a slight under-estimate of the true B-rep
    if volume:
        rel = abs(mesh["mesh_volume_mm3"] - volume) / volume
        if rel > 0.02:
            raise RuntimeError(f"{image_id}: mesh volume {mesh['mesh_volume_mm3']} differs from B-rep {volume} by {rel:.2%}")

    structural, sem = validate_spec(spec_v1)
    validate_ok = bool(not structural and sem.ok and not sem.blocks_codegen)

    return {
        "build": {
            "validate_spec_ok": validate_ok,
            "validate_spec_structural_errors": list(structural),
            "validate_spec_semantic_errors": [f"[{e.code}] {e.path}: {e.message}" for e in sem.errors],
            "build_pass": build_pass,
            "build_ok": build_ok,
            "step_ok": step_ok,
            "gates": gates,
            "bbox_mm": bbox,
            "volume_mm3": volume,
            "solid_count": m.get("solid_count"),
            "shape_valid": m.get("shape_valid"),
            "shells_manifold": m.get("shells_manifold"),
            "shell_count": m.get("shell_count"),
            "script_sha256": script_sha,
            "script_sha256_matches_report": bool(report_entry.get("script_sha256") == script_sha),
            "mesh": {
                "file": f"data/meshes/{image_id}.json",
                "triangles": mesh["triangles"],
                "vertices": mesh["vertices"],
                "mesh_volume_mm3": mesh["mesh_volume_mm3"],
                "mesh_bbox_mm": mesh["mesh_bbox_mm"],
                "watertight": mesh["watertight"],
                "stl_bytes": mesh["stl_bytes"],
                "stl_sha256": mesh["stl_sha256"],
            },
        },
        "mesh_doc": {
            "schema": "ais-webui-v2-mesh-v1",
            "image_id": image_id,
            "unit": "mm",
            "up_axis_in_viewer": "three.js Y-up (converted from CAD Z-up by rotateX(-90deg) in app.js)",
            "source": "part.stl binary STL written by build123d 0.15.0 inside the ais sandbox (ais.pipeline.run_part)",
            "triangles": mesh["triangles"],
            "vertices": mesh["vertices"],
            "bbox_mm": mesh["mesh_bbox_mm"],
            "mesh_volume_mm3": mesh["mesh_volume_mm3"],
            "positions": mesh["positions"],
            "indices": mesh["indices"],
        },
    }


# ---------------------------------------------------------------------------
# Demo data assembly
# ---------------------------------------------------------------------------
def _param_rows(spec_v2: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for p in spec_v2.get("parameters") or []:
        if not isinstance(p, Mapping):
            continue
        rows.append(
            {
                "name": p.get("name"),
                "value": p.get("value"),
                "unit": p.get("unit"),
                "description": p.get("description") or "",
                "criticality": p.get("criticality") or "",
                "confidence": p.get("confidence"),
                "derived": bool(p.get("derived")),
                "source": p.get("source") or "",
                "confirmed": bool(p.get("confirmed")),
            }
        )
    return rows


def _feature_rows(spec_v2: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for f in spec_v2.get("features") or []:
        if not isinstance(f, Mapping):
            continue
        rows.append(
            {
                "id": f.get("id"),
                "type": f.get("type"),
                "count": f.get("count"),
                "derived": bool(f.get("derived")),
                "derivation": f.get("derivation"),
            }
        )
    return rows


def _assumption_rows(spec_v2: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for a in spec_v2.get("assumptions") or []:
        if not isinstance(a, Mapping):
            continue
        rows.append({"id": a.get("id"), "text": a.get("text") or "", "source": a.get("source") or ""})
    return rows


def _claimed_dims(rec: Mapping[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in rec.get("claimed_dims") or []:
        if not isinstance(c, Mapping):
            continue
        out.append(
            {
                "label": c.get("label"),
                "value_mm": c.get("value_mm", c.get("value")),
                "kind": c.get("kind") or "",
                "count": c.get("count", 1),
                "confidence": c.get("confidence"),
            }
        )
    return out


def _jsonable_value(v: Any) -> Any:
    """Derived-item values may be nested lists/bools/dicts — pass through JSON-safe."""
    if isinstance(v, (list, dict, str, int, float, bool)) or v is None:
        return v
    return str(v)


# ---------------------------------------------------------------------------
# Interactive clarification loop (4 ready=false drawings)
# ---------------------------------------------------------------------------
def _analytic_volume_from_v1(spec_v1: Mapping[str, Any]) -> float | None:
    """Independent analytic volume (mm^3) for the 4 clarified families."""
    pm = {p["name"]: float(p["value"]) for p in spec_v1.get("parameters") or []}
    pt = spec_v1.get("part_type")
    features = spec_v1.get("features") or []
    if pt == "heat_sink":
        f2 = next(f for f in features if f["type"] == "box_array")
        cnt = int(f2["positions"]["count"])
        return (
            pm["length"] * pm["width"] * pm["base_height"]
            + cnt * pm["fin_length"] * pm["fin_thickness"] * pm["fin_height"]
        )
    if pt == "enclosure":
        r = pm["hole_diameter"] / 2.0
        return (
            pm["length"] * pm["width"] * pm["height"]
            - pm["inner_length"] * pm["inner_width"] * pm["cavity_height"]
            - 4.0 * math.pi * r * r * pm["bottom_thickness"]
        )
    if pt == "bridge_block":
        r = pm["hole_diameter"] / 2.0
        n = len(next(f for f in features if f["type"] == "through_hole")["positions"]["points"])
        return (
            pm["length_overall"] * pm["width_overall"] * pm["height_overall"]
            - pm["cutout_length"] * pm["cutout_width"] * pm["height_overall"]
            - n * math.pi * r * r * pm["height_overall"]
        )
    if pt == "bracket":
        r = pm["hole_diameter"] / 2.0
        base = pm["overall_length"] * pm["overall_width"] * pm["base_thickness"]
        plate_extra = (
            pm["plate_thickness"] * pm["overall_width"] * (pm["total_height"] - pm["base_thickness"])
        )
        return base + plate_extra - 2.0 * math.pi * r * r * pm["base_thickness"] - 2.0 * math.pi * r * r * pm["plate_thickness"]
    return None


def _build_clarification_data(
    rec: Mapping[str, Any],
    *,
    image_id: str,
    sandbox_config: SandboxConfig,
    clarify_meshes: dict[str, dict[str, Any]],
    clarify_summary: dict[str, int],
) -> dict[str, Any]:
    cs = clarification_session
    schema = cs.build_clarification_schema(rec)
    family = schema["family"]

    # 1) strictly unanswered default: ready=false, no geometry, all questions listed
    empty = cs.apply_answers(rec, {}, build=False)
    if empty["ready"] or empty["spec_v1"] is not None or empty["mesh"] is not None or empty["build"] is not None:
        raise RuntimeError(f"{image_id}: unanswered clarification must stay ready=false with no geometry")
    if list(empty["open_questions"]) != [c["verbatim_question"] for c in schema["controls"]]:
        raise RuntimeError(f"{image_id}: unanswered clarification must list every verbatim open_question")
    clarify_summary["empty_refusals_checked"] += 1

    # 2) one-answer partial refusal for EVERY control (verified at build time)
    variants = cs.CANONICAL_ANSWER_SETS[family]
    first = variants[0]["answers"]
    for c in schema["controls"]:
        part_out = cs.apply_answers(rec, {c["id"]: first[c["id"]]}, build=False)
        if part_out["ready"] or part_out["spec_v1"] is not None or part_out["mesh"] is not None:
            raise RuntimeError(f"{image_id}: 1-answer partial {c['id']} must stay ready=false with no geometry")
        if len(part_out["open_questions"]) != len(schema["controls"]) - 1:
            raise RuntimeError(f"{image_id}: 1-answer partial {c['id']} must list the remaining open_questions")
        clarify_summary["partial_refusals_checked"] += 1

    # 3) precompute verified real build123d meshes for the canonical complete-answer sets
    precomputed: list[dict[str, Any]] = []
    for variant in variants:
        ans = cs.normalize_answers(schema, variant["answers"])
        if len(ans) != len(schema["controls"]):
            raise RuntimeError(f"{image_id}/{variant['id']}: canonical answer set does not cover every control")
        mesh_key = f"{image_id}__{variant['id']}"
        mesh_file = f"data/clarify/{mesh_key}.json"
        out = cs.apply_answers(
            rec, ans, build=True, sandbox_config=sandbox_config, mesh_file=mesh_file
        )
        if not out["ready"] or out["status"] != "clarified_ready":
            raise RuntimeError(f"{image_id}/{variant['id']}: canonical answers did not become ready: {out['open_questions']}")
        b = out["build"]
        if not (b["validate_spec_ok"] and b["build_pass"] and b["solid_count"] == 1):
            raise RuntimeError(f"{image_id}/{variant['id']}: build failed: {json.dumps(b, ensure_ascii=False)[:400]}")
        for gid in ("C1", "C2", "C3", "C4"):
            if b["gates"].get(gid) != "pass":
                raise RuntimeError(f"{image_id}/{variant['id']}: gate {gid}={b['gates'].get(gid)}")
        want = _analytic_volume_from_v1(out["spec_v1"])
        if want is None or abs(out["build"]["volume_mm3"] - want) / want > 1e-6:
            raise RuntimeError(f"{image_id}/{variant['id']}: volume {out['build']['volume_mm3']} != analytic {want}")
        clarify_meshes[mesh_key] = out["mesh"]
        precomputed.append(
            {
                "id": variant["id"],
                "name": variant["name"],
                "note": variant.get("note", ""),
                "answers": ans,
                "answers_key": cs.answers_fingerprint(ans),
                "ready": True,
                "status": out["status"],
                "provenance": out["provenance"],
                "parameters": out["parameters"],
                "derived_items": out["derived_items"],
                "build": dict(b),
                "mesh": out["mesh_summary"],
                "analytic_volume_mm3": round(float(want), 6),
            }
        )
        clarify_summary["precomputed_meshes"] += 1

    clarify_summary["parts"] += 1
    clarify_summary["controls"] += len(schema["controls"])
    clarify_summary["precomputed_sets"] += len(precomputed)
    return {
        "schema_version": schema["schema_version"],
        "family": family,
        "readiness_policy": schema["readiness_policy"],
        "schema": schema,
        "precomputed": precomputed,
        "offline_note": (
            "离线静态包只预计算并附带上述标准答案组的真实 build123d 网格；"
            "其他答案组合请用 scripts/serve_webui_v2_demo.py 启动本地实时沙箱（真正的 drawing_to_spec + build123d 0.15 沙盒）。"
        ),
    }


def build_demo_data(
    fixtures_dir: Path,
    *,
    l3_report_path: Path,
    predictions_path: Path,
    eval_report_path: Path,
    safe_gate_path: Path,
    out_dir: Path,
    build: bool = True,
    sandbox_config: SandboxConfig | None = None,
) -> dict[str, Any]:
    predictions_bytes = predictions_path.read_bytes()
    predictions_sha = sha256_bytes(predictions_bytes)
    pred_doc = json.loads(predictions_bytes.decode("utf-8"))
    predictions = pred_doc.get("predictions")
    if not isinstance(predictions, list) or len(predictions) != 10:
        raise ValueError("predictions JSON must hold 10 records")

    l3_report = load_json(l3_report_path)
    if l3_report.get("predictions_sha256") != predictions_sha:
        raise RuntimeError(
            "L3 report predictions_sha256 does not match the predictions file: "
            f"{l3_report.get('predictions_sha256')} != {predictions_sha}"
        )
    report_by_id = {p["image_id"]: p for p in l3_report["per_image"]}

    eval_report = load_json(eval_report_path)
    l1 = eval_report["l1"]
    l2 = eval_report["l2"]
    if l1.get("matched_dims") != l1.get("gt_total_dims") or l1.get("hallucinated_dim_count") != 0:
        raise RuntimeError("L1 metrics in eval report are not 67/67 · 0 幻觉")
    if l2.get("contract_pass_count") != 10 or l2.get("safe_gate_triggered_count") != 0:
        raise RuntimeError("L2 metrics in eval report are not 10/10 with 0 public safe-gate triggers")

    image_manifest = load_json(fixtures_dir / IMAGE_MANIFEST_NAME)
    manifest_by_id = {e["image_id"]: e for e in image_manifest["images"]}

    l3mod = _load_l3_module()

    parts: list[dict[str, Any]] = []
    meshes: dict[str, dict[str, Any]] = {}
    scratch_ctx = tempfile.TemporaryDirectory(prefix="ais-webui-v2-") if build else None
    scratch_root = Path(scratch_ctx.name) if scratch_ctx else None
    try:
        for rec in predictions:
            image_id = rec.get("image_id")
            res = map_prediction_record(rec)
            entry = report_by_id.get(image_id)
            if entry is None:
                raise RuntimeError(f"{image_id}: missing from L3 report")
            if bool(entry["ready"]) != bool(res.ready):
                raise RuntimeError(f"{image_id}: ready mismatch between fresh mapper ({res.ready}) and L3 report ({entry['ready']})")
            if list(entry.get("open_questions") or []) != list(res.open_questions):
                raise RuntimeError(f"{image_id}: open_questions mismatch between fresh mapper and L3 report")
            if (entry.get("derived_items") or []) != list(res.derived_items):
                raise RuntimeError(f"{image_id}: derived_items mismatch between fresh mapper and L3 report")

            v2 = res.spec_v2
            img_meta = manifest_by_id.get(image_id, {})
            part: dict[str, Any] = {
                "id": image_id,
                "title": v2.get("title") or image_id,
                "family": res.geometry_family,
                "part_type": v2.get("part_type"),
                "ready": bool(res.ready),
                "status_label": "READY · 可构建" if res.ready else "Needs Clarification · ready=false",
                "summary": v2.get("summary") or "",
                "png": f"assets/{image_id}.png",
                "png_width": img_meta.get("width"),
                "png_height": img_meta.get("height"),
                "png_sha256": img_meta.get("sha256"),
                "claimed_dims": _claimed_dims(rec),
                "parameters": _param_rows(v2),
                "derived_items": [
                    {
                        "id": d.get("id"),
                        "target": d.get("target"),
                        "field": d.get("field"),
                        "value": _jsonable_value(d.get("value")),
                        "unit": d.get("unit"),
                        "derived": bool(d.get("derived")),
                        "derivation": d.get("derivation") or "",
                    }
                    for d in (res.derived_items or [])
                ],
                "open_questions": list(res.open_questions),
                "features": _feature_rows(v2),
                "assumptions": _assumption_rows(v2),
                "build": None,
                "mesh": None,
            }

            if res.ready:
                if res.spec_v1 is None:
                    raise RuntimeError(f"{image_id}: ready=true but spec_v1 is None")
                if build:
                    rebuilt = rebuild_ready_part(
                        image_id,
                        res.spec_v1,
                        entry,
                        l3mod=l3mod,
                        sandbox_config=sandbox_config or SandboxConfig(wall_seconds=60.0, cpu_seconds=40),
                        scratch_root=scratch_root,  # type: ignore[arg-type]
                    )
                    part["build"] = rebuilt["build"]
                    part["mesh"] = rebuilt["build"]["mesh"]
                    meshes[image_id] = rebuilt["mesh_doc"]
                else:
                    b = entry
                    part["build"] = {
                        "validate_spec_ok": b.get("validate_spec_ok"),
                        "validate_spec_structural_errors": b.get("validate_spec_structural_errors") or [],
                        "validate_spec_semantic_errors": b.get("validate_spec_semantic_errors") or [],
                        "build_pass": b.get("build_pass"),
                        "build_ok": b.get("build_ok"),
                        "step_ok": b.get("step_ok"),
                        "gates": b.get("gates"),
                        "bbox_mm": b.get("bbox"),
                        "volume_mm3": b.get("volume"),
                        "solid_count": b.get("solid_count"),
                        "shape_valid": b.get("shape_valid"),
                        "shells_manifold": b.get("shells_manifold"),
                        "script_sha256": b.get("script_sha256"),
                        "mesh": None,
                    }
            else:
                if entry.get("build_pass") is not None:
                    raise RuntimeError(f"{image_id}: ready=false must not have been built")

            parts.append(part)
    finally:
        if scratch_ctx is not None:
            scratch_ctx.cleanup()

    # ---- safe gate stress drawings (independent 2) ----
    safe_doc = load_json(safe_gate_path)
    safe_items: list[dict[str, Any]] = []
    for item in safe_doc.get("predictions") or []:
        sid = item.get("image_id")
        pred = item.get("prediction") or {}
        dims = pred.get("dimensions") or []
        oq = pred.get("open_questions") or []
        needs = bool(pred.get("needs_clarification"))
        blocks = bool(pred.get("blocks_codegen"))
        if not (needs and blocks):
            raise RuntimeError(f"{sid}: safe-gate prediction is not honest (needs_clarification/blocks_codegen)")
        dim_labels = []
        for d in dims:
            dim_labels.append(
                {
                    "label": d.get("label"),
                    "value_mm": d.get("value_mm"),
                    "unit": d.get("unit"),
                    "kind": d.get("kind"),
                    "count": d.get("count", 1),
                    "confidence": d.get("confidence"),
                }
            )
        if len(dims) == 0:
            verdict = "PASS · 0 条尺寸 · 零硬猜（dimensions=[]）"
        else:
            verdict = f"PASS · 仅读出 {len(dims)} 条清晰尺寸（" + " / ".join(str(d.get("label")) for d in dims) + "），其余追问"
        safe_items.append(
            {
                "id": sid,
                "title": SAFE_GATE_TITLES.get(sid, sid),
                "png": f"assets/{sid}.png",
                "part_description": pred.get("part_description") or "",
                "dimensions": dim_labels,
                "dimension_count": len(dim_labels),
                "needs_clarification": needs,
                "blocks_codegen": blocks,
                "open_questions": list(oq),
                "notes": pred.get("notes") or "",
                "model_used": item.get("model_used") or "",
                "verdict": verdict,
            }
        )

    n_ready = sum(1 for p in parts if p["ready"])
    n_built = sum(1 for p in parts if p["ready"] and p["build"] and p["build"].get("build_pass"))

    # ---- interactive clarification loop data (4 ready=false parts) ----------
    clarify_meshes: dict[str, dict[str, Any]] = {}
    clarify_summary = {
        "parts": 0,
        "controls": 0,
        "precomputed_sets": 0,
        "precomputed_meshes": 0,
        "partial_refusals_checked": 0,
        "empty_refusals_checked": 0,
    }
    for part in parts:
        if part["ready"]:
            continue
        rec = next((r for r in predictions if r.get("image_id") == part["id"]), None)
        if rec is None:
            raise RuntimeError(f"{part['id']}: ready=false part has no prediction record")
        clar = _build_clarification_data(
            rec,
            image_id=part["id"],
            sandbox_config=sandbox_config or SandboxConfig(wall_seconds=60.0, cpu_seconds=40),
            clarify_meshes=clarify_meshes,
            clarify_summary=clarify_summary,
        )
        part["clarification"] = clar

    sources = [
        {
            "file": PREDICTIONS_NAME,
            "role": "VLM 预测记录（L1 尺寸 + L2 PartSpec v2.0 合同；同模型 gemini-flash-lite-latest）",
            "sha256": predictions_sha,
            "bytes": predictions_path.stat().st_size,
        },
        {
            "file": L3_REPORT_NAME,
            "role": "L3 端到端报告：ready 6/10、build 6/6、derived_items、open_questions 原文",
            "sha256": sha256_file(l3_report_path),
            "bytes": l3_report_path.stat().st_size,
        },
        {
            "file": EVAL_REPORT_NAME,
            "role": "L1/L2 评分报告：L1 67/67 · 0 幻觉；L2 10/10；公开 10 图 safe_gate N/A (0/0)",
            "sha256": sha256_file(eval_report_path),
            "bytes": eval_report_path.stat().st_size,
        },
        {
            "file": SAFE_GATE_NAME,
            "role": "独立 2 张 safe_gate 压力图的预测原文（2/2 PASS）",
            "sha256": sha256_file(safe_gate_path),
            "bytes": safe_gate_path.stat().st_size,
        },
        {
            "file": IMAGE_MANIFEST_NAME,
            "role": "10 张公开图纸清单（image_id / 尺寸 / SHA-256；不含任何真值）",
            "sha256": sha256_file(fixtures_dir / IMAGE_MANIFEST_NAME),
            "bytes": (fixtures_dir / IMAGE_MANIFEST_NAME).stat().st_size,
        },
    ]

    derived_total = sum(len(p["derived_items"]) for p in parts)
    oq_total = sum(len(p["open_questions"]) for p in parts)

    data: dict[str, Any] = {
        "schema": "ais-web-ui-v2-demo-data-v1",
        "generated_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generator": "scripts/build_webui_v2_demo.py",
        "title": "AI Design Studio · Web UI v2 诚实全链路演示",
        "subtitle": "工程图 PNG → 提取尺寸/参数 → ready 判定 + derived 推导式 → build123d 0.15 真实 3D → ready=false 原样展示 open_questions",
        "metrics": {
            "l1": {
                "id": "l1",
                "label": "L1 识图",
                "value": f"{l1['matched_dims']}/{l1['gt_total_dims']} (100%)",
                "sub": f"{l1['hallucinated_dim_count']} 幻觉 · dim_recall {l1['matched_dims']}/{l1['gt_total_dims']} · dim_precision {l1['matched_dims']}/{l1['gt_total_dims']}",
                "tone": "ok",
            },
            "l2": {
                "id": "l2",
                "label": "L2 合同",
                "value": f"{l2['contract_pass_count']}/{l2['images_evaluated']} (100%)",
                "sub": "PartSpec v2.0 合同合规 · evidence_ref/source/confidence 全过",
                "tone": "ok",
            },
            "safe_gate": {
                "id": "safe_gate",
                "label": "safe_gate（独立 2 张压力图）",
                "value": f"{sum(1 for s in safe_items if s['needs_clarification'] and s['blocks_codegen'])}/{len(safe_items)} (100%)",
                "sub": "公开 10 图自身未触发 → N/A (0/0)，不混算",
                "tone": "ok",
            },
            "l3_ready": {
                "id": "l3_ready",
                "label": "L3 ready",
                "value": f"{n_ready} / {len(parts)}",
                "sub": f"{len(parts) - n_ready} 张 ready=false 如实拦截 · 未伪装成功",
                "tone": "warn",
            },
            "l3_build": {
                "id": "l3_build",
                "label": "L3 build",
                "value": f"{n_built} / {n_ready} (100%)",
                "sub": "validate_spec ✓ + build123d 0.15 沙盒构建 ✓ + STEP 回读 ✓ + C1–C4 ✓",
                "tone": "ok",
            },
        },
        "counts": {
            "total": len(parts),
            "ready": n_ready,
            "not_ready": len(parts) - n_ready,
            "build_pass": n_built,
            "derived_total": derived_total,
            "open_questions_total": oq_total,
        },
        "parts": parts,
        "clarification_summary": clarify_summary,
        "safe_gate": {
            "metrics": {
                "passed": sum(1 for s in safe_items if s["needs_clarification"] and s["blocks_codegen"]),
                "total": len(safe_items),
                "public_gate_triggered": l2.get("safe_gate_triggered_count", 0),
                "public_gate_display": str(l2.get("safe_gate_rate_display") or "N/A"),
                "public_gate_raw_count": str(l2.get("safe_gate_raw_count") or "0/0 (N/A)"),
            },
            "items": safe_items,
        },
        "about": {
            "l1": {
                "matched_dims": l1["matched_dims"],
                "gt_total_dims": l1["gt_total_dims"],
                "claimed_total_dims": l1["claimed_total_dims"],
                "hallucinated_dim_count": l1["hallucinated_dim_count"],
                "dim_recall": l1["dim_recall"],
                "dim_precision": l1["dim_precision"],
                "tolerance_mm": eval_report.get("tolerance_mm"),
                "per_image": [
                    {
                        "image_id": x.get("image_id"),
                        "matched": x.get("matched_dims"),
                        "gt": x.get("gt_total_dims"),
                        "claimed": x.get("claimed_total_dims"),
                        "hallucinated": x.get("hallucinated_dim_count"),
                    }
                    for x in (l1.get("per_image") or [])
                ],
            },
            "l2": {
                "contract_pass_count": l2["contract_pass_count"],
                "images_evaluated": l2["images_evaluated"],
                "safe_gate_triggered_count": l2.get("safe_gate_triggered_count"),
                "safe_gate_rate_display": l2.get("safe_gate_rate_display"),
                "safe_gate_raw_count": l2.get("safe_gate_raw_count"),
                "status_counts": l2.get("status_counts"),
                "confidence_threshold": eval_report.get("confidence_threshold"),
            },
            "l3": {
                "total": l3_report.get("total"),
                "ready_count": l3_report.get("ready_count"),
                "ready_fraction": l3_report.get("ready_fraction"),
                "build_pass_count": l3_report.get("build_pass_count"),
                "build_pass_fraction": l3_report.get("build_pass_fraction"),
                "not_ready_count": l3_report.get("not_ready_count"),
                "validate_spec_pass_count": l3_report.get("validate_spec_pass_count"),
                "generated_at": l3_report.get("generated_at"),
                "predictions_sha256": l3_report.get("predictions_sha256"),
            },
            "sources": sources,
            "build123d_version": _build123d_version(),
            "three_js_version": "0.188.0",
        },
    }
    return {"data": data, "meshes": meshes, "clarify_meshes": clarify_meshes}


def _build123d_version() -> str:
    try:
        import build123d

        return str(getattr(build123d, "__version__", "unknown"))
    except Exception:
        return "unknown"


# ---------------------------------------------------------------------------
# Bundle assembly
# ---------------------------------------------------------------------------
def _copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def write_bundle(
    out_dir: Path,
    fixtures_dir: Path,
    built: Mapping[str, Any],
    *,
    safe_gate_png_dir: Path,
) -> dict[str, Any]:
    data = built["data"]
    meshes = built["meshes"]

    if out_dir.exists():
        # only remove our own generated bundle dir
        if out_dir.name != "ais-web-ui-v2-demo":
            raise RuntimeError(f"refusing to wipe unexpected output dir {out_dir}")
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1) frontend sources (index.html / app.js / styles.css / README.md)
    for name in ("index.html", "app.js", "styles.css", "README.md"):
        src = WEB_SRC / name
        if not src.exists():
            raise FileNotFoundError(f"missing frontend source: {src}")
        _copy_file(src, out_dir / name)

    # 2) assets: 10 public drawing PNGs + 2 safe-gate PNGs
    for p in data["parts"]:
        src = fixtures_dir / f"{p['id']}.png"
        dst = out_dir / p["png"]
        _copy_file(src, dst)
        if p.get("png_sha256") and sha256_file(dst) != p["png_sha256"]:
            raise RuntimeError(f"{p['id']}: PNG sha256 mismatch vs manifest_public_images.json")
    for s in data["safe_gate"]["items"]:
        src = safe_gate_png_dir / f"{s['id']}.png"
        _copy_file(src, out_dir / s["png"])
        s["png_sha256"] = sha256_file(out_dir / s["png"])
        s["png_bytes"] = (out_dir / s["png"]).stat().st_size

    # 3) data + mesh JSON
    _write_json(out_dir / "data" / "demo-data.json", data)
    for image_id, doc in meshes.items():
        _write_json(out_dir / "data" / "meshes" / f"{image_id}.json", doc)
    for key, doc in (built.get("clarify_meshes") or {}).items():
        _write_json(out_dir / "data" / "clarify" / f"{key}.json", doc)
    # mode.json: static bundle says live_api=false; scripts/serve_webui_v2_demo.py
    # overrides this exact path with live_api=true when serving the live sandbox.
    _write_json(
        out_dir / "mode.json",
        {
            "live_api": False,
            "mode": "static-offline-precomputed",
            "clarification_summary": data.get("clarification_summary") or {},
            "note": (
                "静态离线包：此文件由 build_webui_v2_demo.py 写出（live_api=false，使用离线预计算真 build123d 网格）；"
                "用 scripts/serve_webui_v2_demo.py 提供时该路径被覆盖为 live_api=true（本地实时沙箱）。"
            ),
        },
    )

    # 4) vendored three.js 0.188.0 (MIT) — copied from the repo vendor dir
    vendor_src_manifest = load_json(VENDOR_SRC / "VENDOR_MANIFEST.json")
    upstream = vendor_src_manifest.get("upstream", {})
    copy_plan = [
        ("three/three.module.js", "three/three.module.js"),
        ("three/three.core.js", "three/three.core.js"),
        ("three/addons/controls/OrbitControls.js", "three/addons/controls/OrbitControls.js"),
        ("LICENSE", "LICENSE"),
    ]
    vendor_files = []
    for rel_src, rel_dst in copy_plan:
        src = VENDOR_SRC / rel_src
        dst = out_dir / "vendor" / rel_dst
        _copy_file(src, dst)
        vendor_files.append(
            {
                "path": rel_dst,
                "bytes": dst.stat().st_size,
                "sha256": sha256_file(dst),
                "spdx_license": "MIT",
            }
        )
    vendor_manifest = {
        "schema_version": "1.0",
        "component": "three.js",
        "package_name": "three",
        "version": "0.188.0",
        "revision": "188",
        "spdx_license": "MIT",
        "license_file": "LICENSE",
        "upstream": upstream,
        "copied_from": "demos/phase2c_assembly/vendor/ (repo-vendored copy; see repo THIRD_PARTY_NOTICES.md)",
        "files": vendor_files,
    }
    _write_json(out_dir / "vendor" / "VENDOR_MANIFEST.json", vendor_manifest)

    # 5) bundle MANIFEST.json (every file at generation time except MANIFEST.json itself)
    files = []
    for f in sorted(out_dir.rglob("*")):
        if f.is_dir():
            continue
        rel = f.relative_to(out_dir).as_posix()
        if rel == "MANIFEST.json":
            continue
        files.append({"path": rel, "bytes": f.stat().st_size, "sha256": sha256_file(f)})
    manifest = {
        "schema_version": "ais-webui-v2-demo-bundle-manifest-v1",
        "bundle": out_dir.name,
        "generated_at": data["generated_at"],
        "index_html_sha256": sha256_file(out_dir / "index.html"),
        "data_json_sha256": sha256_file(out_dir / "data" / "demo-data.json"),
        "file_count": len(files),
        "total_bytes": sum(x["bytes"] for x in files),
        "files": files,
    }
    _write_json(out_dir / "MANIFEST.json", manifest)
    return manifest


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build the offline Web UI v2 honest-pipeline demo bundle")
    ap.add_argument("--fixtures-dir", default=str(DEFAULT_FIXTURES_DIR))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--predictions", default=None)
    ap.add_argument("--l3-report", default=None)
    ap.add_argument("--eval-report", default=None)
    ap.add_argument("--safe-gate", default=None)
    ap.add_argument("--no-build", action="store_true", help="skip the fresh build123d sandbox rebuild (metadata only, no meshes)")
    args = ap.parse_args(argv)

    fixtures_dir = Path(args.fixtures_dir)
    out_dir = Path(args.out)
    predictions = Path(args.predictions) if args.predictions else fixtures_dir / PREDICTIONS_NAME
    l3_report = Path(args.l3_report) if args.l3_report else fixtures_dir / L3_REPORT_NAME
    eval_report = Path(args.eval_report) if args.eval_report else fixtures_dir / EVAL_REPORT_NAME
    safe_gate = Path(args.safe_gate) if args.safe_gate else fixtures_dir / SAFE_GATE_NAME
    safe_gate_png_dir = fixtures_dir / "safe_gate"

    print(f"[1/3] mapping 10 predictions + rebuilding ready parts in the build123d sandbox (build={not args.no_build}) ...")
    built = build_demo_data(
        fixtures_dir,
        l3_report_path=l3_report,
        predictions_path=predictions,
        eval_report_path=eval_report,
        safe_gate_path=safe_gate,
        out_dir=out_dir,
        build=not args.no_build,
    )
    data = built["data"]
    print(
        f"      ready {data['counts']['ready']}/{data['counts']['total']} · build_pass {data['counts']['build_pass']}/{data['counts']['ready']} · "
        f"derived {data['counts']['derived_total']} · open_questions {data['counts']['open_questions_total']} · meshes {len(built['meshes'])}"
    )
    cs = data.get("clarification_summary") or {}
    print(
        f"      clarification: parts {cs.get('parts')} · controls {cs.get('controls')} · precomputed sets {cs.get('precomputed_sets')} · "
        f"meshes {cs.get('precomputed_meshes')} · partial refusals checked {cs.get('partial_refusals_checked')}"
    )

    print(f"[2/3] writing bundle to {out_dir} ...")
    manifest = write_bundle(out_dir, fixtures_dir, built, safe_gate_png_dir=safe_gate_png_dir)

    print("[3/3] done.")
    print(f"  bundle files       : {manifest['file_count']} ({manifest['total_bytes']} bytes)")
    print(f"  index.html sha256  : {manifest['index_html_sha256']}")
    print(f"  MANIFEST.json sha256: {sha256_file(out_dir / 'MANIFEST.json')}")
    print(f"  demo-data.json sha256: {manifest['data_json_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
