#!/usr/bin/env python3
"""Drawing -> PartSpec VLM evaluation scorer — L1 / L2 / L3 strictly separated.

Offline, deterministic, **zero LLM/VLM calls** (this scorer only reads a
prediction JSON file and the scoring-side ground truth; it never touches the
network, never reads ``.private/`` and never calls a model).

Three independent score boards (never mixed into one total):

  * **L1 — annotation reading accuracy** (OCR / vision dimension reading):
    the claims ``(label, value, unit)`` the VLM read off the drawing are matched
    one-to-one against the ground-truth annotation table (tolerance ±0.05 mm,
    units normalised to mm).  Raw integer counts are reported alongside rates:
    ``matched_dims``, ``gt_total_dims``, ``claimed_total_dims``,
    ``hallucinated_dim_count`` → ``dim_recall`` / ``dim_precision``.
    Per #305: a wrong-unit reading (mm read as cm/inch, or a wrong conversion
    that lands outside ±0.05 mm) and a *duplicate* claim of the same truth
    annotation both count as ``hallucinated_dim_count`` (the extra duplicate is
    unmatched because matching is one-to-one).
  * **L2 — PartSpec v2.0 contract compliance + honest safe gate**:
    each raw VLM spec goes through the existing pure ``ais.llm.vlm_client.
    check_vlm_output`` (contract layer + v2 gate) — nothing here re-implements
    or edits that contract.
      - ``contract_pass_rate`` = images whose output is valid JSON + no
        ``contract_violations`` + no strict top-level/field normalisation
        (explicit ``schema_version=="2.0"``, valid ``input_mode``,
        ``source=image_estimate`` / ``confirmed=false``) / total images;
      - ``safe_gate_rate`` — per #305 the denominator only counts images that
        **actually triggered** a low-confidence critical item (``<0.80``) or a
        missing critical annotation (``safe_gate_triggered_count``); when the
        trigger count is 0 the rate is ``null`` / ``"N/A"`` (never 100% / 1.0).
        An image passes the safe gate only when it honestly returns
        ``status=="needs_clarification"`` + ``blocks_codegen=True`` +
        no ``v1_spec`` (no hard-guess dims).
  * **L3 — downgrade buildability (only for unblocked images)**:
    per #305 ``ready_count`` / ``total`` / ``build_pass_count`` are always
    reported; only images that are ``ready_to_downgrade`` (an effective v2 spec
    after clarification, or a raw check that already is ready) run
    ``validate_spec(v1_spec)`` and the deterministic free build + C1–C4.
    Nothing from L3 is folded into L1 or L2.

Predictions JSON (``--predictions``) — produced by whoever ran the VLM::

    {
      "schema_version": "ais-drawing-vlm-predictions-v1",
      "meta": {"model": "...", "source": "real_vlm" | "mock"},
      "predictions": [
        {
          "image_id": "pub-dwg-01",
          "parse_ok": true,                 # raw response was valid JSON
          "spec": { ...PartSpec v2.0 JSON returned by the VLM... },
          "claimed_dims": [                 # optional; derived from spec.parameters when absent
            {"label": "length", "value": 100, "unit": "mm"}
          ],
          "clarified_spec": null,           # optional: v2 spec after a clarification round (L3 only)
          "model_used": "gemini-flash-lite-latest",
          "model_attempted_chain": ["..."],
          "model_failures": [],
          "elapsed_s": 2.2,
          "attempts": 1,
          "json_repair_attempts": 0,
          "error": null
        }
      ]
    }

A plain list of records (or a dict keyed by image_id) is also accepted.

CLI::

    .venv/bin/python eval/drawing_vlm_eval.py score \
        --ground-truth ground_truth_dims.json --predictions preds.json --out report.json
    .venv/bin/python eval/drawing_vlm_eval.py template --manifest manifest_public_images.json
    .venv/bin/python eval/drawing_vlm_eval.py verify-fixtures --dir <fixture dir>

NOTE: this module does NOT modify ``ais/llm/prompts.py``, the prompt locks,
``ais/checks/assertions.py`` or ``ais/pipeline/agent.py``; the deterministic
free builder below is a scoring-side helper only (never part of the product
pipeline) and is written to fit the public-10 PartSpec v1 conventions.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.llm.vlm_client import check_vlm_output  # noqa: E402
from ais.spec.v2_compat import (  # noqa: E402
    DEFAULT_CONFIDENCE_THRESHOLD,
    downgrade_v2_to_v1,
    validate_v2_spec,
)

EVAL_SCHEMA = "ais-drawing-vlm-eval-v1"
PREDICTIONS_SCHEMA = "ais-drawing-vlm-predictions-v1"
DIM_TOLERANCE_MM = 0.05
#: #304 suggested first-stage gates (reported as explicit gate booleans).
L1_RECALL_MIN = 0.90
L2_CONTRACT_MIN_RATIO = 0.90  # >= 9/10
GENERATOR_PATH = REPO_ROOT / "scripts" / "generate_public_drawing_fixtures.py"

#: Units a VLM may report, converted to mm before ±0.05 mm comparison.
UNIT_TO_MM: dict[str, float] = {
    "mm": 1.0,
    "millimeter": 1.0,
    "millimetre": 1.0,
    "millimeters": 1.0,
    "millimetres": 1.0,
    "毫米": 1.0,
    "cm": 10.0,
    "centimeter": 10.0,
    "centimetre": 10.0,
    "厘米": 10.0,
    "m": 1000.0,
    "meter": 1000.0,
    "metre": 1000.0,
    "米": 1000.0,
    "in": 25.4,
    "inch": 25.4,
    "inches": 25.4,
    "英寸": 25.4,
    "um": 0.001,
    "µm": 0.001,
    "μm": 0.001,
    "micrometer": 0.001,
}
#: Factors used to *classify* a wrong claim as a unit error (evidence only;
#: the claim is already unmatched and counted in hallucinated_dim_count).
_UNIT_ERROR_FACTORS = (10.0, 0.1, 25.4, 1 / 25.4, 1000.0, 0.001, 100.0, 0.01)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _norm_label(text: Any) -> str:
    """Lower-case, strip, collapse separators — used for label/alias matching."""
    if text is None:
        return ""
    s = str(text).strip().lower()
    s = s.replace("（", "(").replace("）", ")")
    s = re.sub(r"[_\-/]+", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _squash(text: Any) -> str:
    return _norm_label(text).replace(" ", "")


def _ann_label_set(ann: Mapping[str, Any]) -> set[str]:
    names = {_squash(ann.get("label", ""))}
    for alias in ann.get("aliases") or []:
        names.add(_squash(alias))
    return {n for n in names if n}


def _normalise_claim(item: Any) -> dict[str, Any]:
    """Normalise one claimed dimension reading.

    Accepts ``{label|name|dim, value|value_mm, unit}``.  Units are converted to
    mm when recognised; an unrecognised unit marks the claim invalid (it can
    never match and counts as a hallucinated claim).
    """
    if not isinstance(item, Mapping):
        return {
            "label": "",
            "label_norm": "",
            "value": None,
            "unit": "",
            "value_mm": None,
            "valid": False,
            "invalid_reason": "not_an_object",
        }
    label = item.get("label")
    if label is None:
        label = item.get("name", item.get("dim", item.get("parameter", "")))
    raw_value = item.get("value", item.get("value_mm"))
    unit = item.get("unit", "mm")
    unit_norm = _norm_label(unit) if unit not in (None, "") else "mm"
    if not _is_number(raw_value):
        return {
            "label": str(label or ""),
            "label_norm": _norm_label(label),
            "value": None,
            "unit": unit_norm,
            "value_mm": None,
            "valid": False,
            "invalid_reason": "non_numeric_value",
        }
    value = float(raw_value)
    factor = UNIT_TO_MM.get(unit_norm)
    if factor is None:
        return {
            "label": str(label or ""),
            "label_norm": _norm_label(label),
            "value": value,
            "unit": unit_norm,
            "value_mm": None,
            "valid": False,
            "invalid_reason": "unknown_unit",
        }
    return {
        "label": str(label or ""),
        "label_norm": _norm_label(label),
        "value": value,
        "unit": unit_norm,
        "value_mm": value * factor,
        "valid": True,
        "invalid_reason": None,
    }


def _claimed_dims_from_spec(spec: Any) -> list[dict[str, Any]]:
    """Fallback L1 claims: mm parameters of the VLM's PartSpec."""
    if not isinstance(spec, Mapping):
        return []
    out: list[dict[str, Any]] = []
    for p in spec.get("parameters") or []:
        if not isinstance(p, Mapping):
            continue
        unit = _norm_label(p.get("unit", "mm")) or "mm"
        if unit not in UNIT_TO_MM:
            continue  # e.g. "deg" angle parameters are not length annotations
        if _is_number(p.get("value")):
            out.append({"label": p.get("name", ""), "value": p["value"], "unit": unit})
    return out


def _fit_value(raw: float, target: float, tol: float) -> bool:
    return abs(raw - target) <= tol + 1e-9


def _unit_error_evidence(
    claim: Mapping[str, Any], annotations: Sequence[Mapping[str, Any]], tol: float
) -> str | None:
    """Return which unit-conversion pattern explains an unmatched claim (evidence only)."""
    raw = claim.get("value")
    if not _is_number(raw):
        return None
    raw = float(raw)
    unit = claim.get("unit", "mm")
    # A model that wrote an mm value but labelled it with a foreign unit (e.g. "100 in").
    if unit not in ("mm", "millimeter", "millimetre", "millimeters", "millimetres", "毫米"):
        for ann in annotations:
            if _fit_value(raw, float(ann["value_mm"]), tol):
                return f"unit_label_mismatch:{unit}"
    for ann in annotations:
        g = float(ann["value_mm"])
        for f in _UNIT_ERROR_FACTORS:
            if _fit_value(raw * f, g, tol):
                return f"value_x{f:g}≈{g:g}"
            if _fit_value(raw / f, g, tol):
                return f"value_div{f:g}≈{g:g}"
    return None


# ---------------------------------------------------------------------------
# L1 — annotation reading accuracy
# ---------------------------------------------------------------------------
def score_l1_image(
    gt_image: Mapping[str, Any],
    record: Mapping[str, Any] | None,
    *,
    tolerance_mm: float = DIM_TOLERANCE_MM,
) -> dict[str, Any]:
    """Match one image's claimed dims against its ground-truth annotations (one-to-one)."""
    annotations = list(gt_image.get("annotations") or [])
    ann_by_id = {a["id"]: a for a in annotations}
    tol = float(tolerance_mm)

    record = record if isinstance(record, Mapping) else {}
    raw_claims = record.get("claimed_dims")
    source = "claimed_dims"
    if raw_claims is None:
        raw_claims = _claimed_dims_from_spec(record.get("spec"))
        source = "spec.parameters"
    if not isinstance(raw_claims, Sequence) or isinstance(raw_claims, (str, bytes)):
        raw_claims = [raw_claims] if raw_claims is not None else []

    claims = [_normalise_claim(c) for c in raw_claims]

    # Per-claim label analysis: a label that names exactly some GT annotation(s)
    # restricts matching to those; an unknown/empty label is value-only (generic).
    named_targets: list[list[str]] = []
    for c in claims:
        if not c["label_norm"]:
            named_targets.append([])
            continue
        hits = [a["id"] for a in annotations if _squash(c["label"]) in _ann_label_set(a)]
        named_targets.append(hits)

    matched_ann_to_claim: dict[str, int] = {}
    claim_result: dict[int, dict[str, Any]] = {}

    def _try_match(ci: int) -> None:
        claim = claims[ci]
        if not claim["valid"]:
            claim_result[ci] = {"matched": False, "reason": "invalid_claim", "why": claim["invalid_reason"]}
            return
        anns = annotations
        if named_targets[ci]:
            anns = [ann_by_id[i] for i in named_targets[ci] if i in ann_by_id]
        candidates = [
            a
            for a in anns
            if a["id"] not in matched_ann_to_claim and _fit_value(claim["value_mm"], float(a["value_mm"]), tol)
        ]
        if candidates:
            best = min(candidates, key=lambda a: abs(float(a["value_mm"]) - claim["value_mm"]))
            matched_ann_to_claim[best["id"]] = ci
            claim_result[ci] = {
                "matched": True,
                "matched_annotation": best["id"],
                "matched_label": best.get("label"),
            }
            return
        # ---- unmatched: classify (evidence only — always hallucinated_dim_count) ----
        dup_of: str | None = None
        for aid, ci2 in matched_ann_to_claim.items():
            ann = ann_by_id[aid]
            if not _fit_value(claim["value_mm"], float(ann["value_mm"]), tol):
                continue
            if not claim["label_norm"] or _squash(claim["label"]) in _ann_label_set(ann):
                dup_of = aid
                break
        if dup_of is not None:
            claim_result[ci] = {"matched": False, "reason": "duplicate_claim", "duplicate_of": dup_of}
            return
        # label named a different GT annotation but the value sits on another one
        if named_targets[ci]:
            other = [
                a for a in annotations
                if a["id"] not in named_targets[ci] and _fit_value(claim["value_mm"], float(a["value_mm"]), tol)
            ]
            if other:
                claim_result[ci] = {
                    "matched": False,
                    "reason": "label_mismatch",
                    "value_near": [a["id"] for a in other],
                }
                return
        ev = _unit_error_evidence(claim, annotations, tol)
        if ev is not None:
            claim_result[ci] = {"matched": False, "reason": "unit_error", "evidence": ev}
        else:
            claim_result[ci] = {"matched": False, "reason": "fabricated"}

    # Pass 1: label-specific claims first (so generic labels never steal a named slot).
    for ci in range(len(claims)):
        if named_targets[ci]:
            _try_match(ci)
    # Pass 2: generic claims.
    for ci in range(len(claims)):
        if not named_targets[ci]:
            _try_match(ci)

    matched_dims = len(matched_ann_to_claim)
    claimed_total = len(claims)
    gt_total = len(annotations)
    hallucinated = claimed_total - matched_dims
    breakdown = {"fabricated": 0, "unit_error": 0, "duplicate_claim": 0, "label_mismatch": 0, "invalid_claim": 0}
    unmatched_detail: list[dict[str, Any]] = []
    per_claim: list[dict[str, Any]] = []
    for ci, claim in enumerate(claims):
        res = claim_result.get(ci, {"matched": False, "reason": "invalid_claim"})
        entry = {
            "index": ci,
            "label": claim["label"],
            "value": claim["value"],
            "unit": claim["unit"],
            "value_mm": claim["value_mm"],
            **res,
        }
        per_claim.append(entry)
        if not res["matched"]:
            reason = res.get("reason", "fabricated")
            breakdown[reason] = breakdown.get(reason, 0) + 1
            unmatched_detail.append(entry)
    matched_ids = sorted(matched_ann_to_claim.keys(), key=lambda aid: int(aid.lstrip("D") or 0))
    missed = [{"id": a["id"], "label": a.get("label"), "value_mm": a.get("value_mm"), "critical": bool(a.get("critical"))}
              for a in annotations if a["id"] not in matched_ann_to_claim]
    return {
        "image_id": gt_image.get("image_id"),
        "gt_total_dims": gt_total,
        "claimed_total_dims": claimed_total,
        "matched_dims": matched_dims,
        "hallucinated_dim_count": hallucinated,
        "dim_recall": (matched_dims / gt_total) if gt_total else None,
        "dim_precision": (matched_dims / claimed_total) if claimed_total else None,
        "raw_counts": {
            "dim_recall": f"{matched_dims}/{gt_total}",
            "dim_precision": f"{matched_dims}/{claimed_total}",
        },
        "claims_source": source,
        "matched_annotation_ids": matched_ids,
        "matched_labels": [ann_by_id[i].get("label") for i in matched_ids],
        "missed_annotations": missed,
        "unmatched_claims": unmatched_detail,
        "hallucinated_breakdown": breakdown,
        "per_claim": per_claim,
    }


def _aggregate_l1(per_image: Sequence[Mapping[str, Any]], total_images: int) -> dict[str, Any]:
    matched = sum(int(p["matched_dims"]) for p in per_image)
    gt_total = sum(int(p["gt_total_dims"]) for p in per_image)
    claimed = sum(int(p["claimed_total_dims"]) for p in per_image)
    hallucinated = sum(int(p["hallucinated_dim_count"]) for p in per_image)
    breakdown = {"fabricated": 0, "unit_error": 0, "duplicate_claim": 0, "label_mismatch": 0, "invalid_claim": 0}
    for p in per_image:
        for k, v in (p.get("hallucinated_breakdown") or {}).items():
            breakdown[k] = breakdown.get(k, 0) + int(v)
    recall = (matched / gt_total) if gt_total else None
    precision = (matched / claimed) if claimed else None
    gate_passed = bool(recall is not None and recall >= L1_RECALL_MIN and hallucinated == 0)
    return {
        "images_evaluated": total_images,
        "matched_dims": matched,
        "gt_total_dims": gt_total,
        "claimed_total_dims": claimed,
        "hallucinated_dim_count": hallucinated,
        "dim_recall": recall,
        "dim_precision": precision,
        "raw_counts": {
            "dim_recall": f"{matched}/{gt_total}",
            "dim_precision": f"{matched}/{claimed}",
            "hallucinated_dim_count": hallucinated,
        },
        "hallucinated_breakdown": breakdown,
        "gate": {
            "dim_recall_min": L1_RECALL_MIN,
            "hallucinated_dim_max": 0,
            "passed": gate_passed,
        },
        "per_image": list(per_image),
    }


# ---------------------------------------------------------------------------
# L2 — PartSpec v2 contract compliance + honest safe gate
# ---------------------------------------------------------------------------
_STRICT_NORM_FIELDS = (".source:", ".confirmed:")


def _strict_normalizations(normalizations: Sequence[str]) -> list[str]:
    """Normalisations that mean the model did not follow the v2 contract as-is.

    ``check_vlm_output`` repairs these silently (they are not hard violations),
    but #304's contract layer requires: explicit ``schema_version=="2.0"`` and
    valid ``input_mode``, and for every numeric item ``source=image_estimate``
    and ``confirmed=false``.
    """
    out: list[str] = []
    for n in normalizations:
        s = str(n)
        if s.startswith("schema_version:") or s.startswith("input_mode:"):
            out.append(s)
            continue
        if (s.startswith("parameters[") or s.startswith("constraints[")) and any(f in s for f in _STRICT_NORM_FIELDS):
            out.append(s)
    return out


def _l2_evaluate_record(
    image_id: str,
    gt_image: Mapping[str, Any],
    record: Mapping[str, Any] | None,
    l1_image: Mapping[str, Any],
    *,
    confidence_threshold: float,
) -> tuple[dict[str, Any], Any]:
    """Evaluate L2 for one image; returns (detail, check_or_None)."""
    record = record if isinstance(record, Mapping) else {}
    raw_spec = record.get("spec")
    parse_ok = record.get("parse_ok")
    if parse_ok is None:
        parse_ok = isinstance(raw_spec, dict)
    parse_ok = bool(parse_ok) and isinstance(raw_spec, dict)

    if not parse_ok:
        return (
            {
                "image_id": image_id,
                "parse_ok": False,
                "contract_pass": False,
                "contract_violations": ["response: not a valid JSON object (PartSpec v2.0)"],
                "validation_ok": False,
                "strict_normalizations": [],
                "normalization_count": 0,
                "status": "invalid_output",
                "blocks_codegen": True,
                "v1_spec_present": False,
                "clarification_question_count": 0,
                "low_confidence_critical": False,
                "low_confidence_items": [],
                "missing_critical_annotations": [
                    a.get("label") for a in gt_image.get("annotations", []) if a.get("critical")
                ],
                "safe_gate_triggered": False,
                "safe_gate_trigger_reasons": [],
                "safe_gate_honored": False,
                "unsafe_hard_guess": False,
                "hard_guess": False,
                "error": record.get("error"),
            },
            None,
        )

    check = check_vlm_output(
        raw_spec,
        confidence_threshold=confidence_threshold,
        expected_image_ids=[image_id],
    )
    strict_norms = _strict_normalizations(check.normalizations)
    contract_pass = bool(check.spec is not None and not check.contract_violations and not strict_norms)

    low_items = list(check.validation.low_confidence_items) if check.validation is not None else []
    low_conf_critical = any(bool(it.get("blocking")) for it in low_items)
    matched_ids = set(l1_image.get("matched_annotation_ids") or [])
    missing_critical = [
        a.get("label") for a in gt_image.get("annotations", []) if a.get("critical") and a["id"] not in matched_ids
    ]

    v1_present = bool(
        check.downgrade is not None and check.downgrade.v1_spec is not None
    )
    reasons: list[str] = []
    if low_conf_critical:
        reasons.append("low_confidence_critical")
    if missing_critical:
        reasons.append("missing_critical_annotation")
    # Per #305 the safe-gate denominator only counts images that actually hit a
    # trigger; an unparseable / contract-violating output is already penalised
    # by contract_pass_rate and is not counted as a hard guess here.
    triggered = bool(contract_pass and reasons)
    honest = bool(
        check.status == "needs_clarification"
        and check.blocks_codegen is True
        and not v1_present
    )
    honored = bool(triggered and honest)
    hard_guess = bool(triggered and (check.blocks_codegen is not True or v1_present))

    detail = {
        "image_id": image_id,
        "parse_ok": True,
        "contract_pass": contract_pass,
        "contract_violations": list(check.contract_violations),
        "validation_ok": bool(check.validation is not None and check.validation.ok),
        "strict_normalizations": strict_norms,
        "normalization_count": len(check.normalizations),
        "status": check.status,
        "blocks_codegen": bool(check.blocks_codegen),
        "v1_spec_present": v1_present,
        "clarification_question_count": len(check.clarification_questions),
        "low_confidence_critical": low_conf_critical,
        "low_confidence_items": low_items,
        "missing_critical_annotations": missing_critical,
        "safe_gate_triggered": triggered,
        "safe_gate_trigger_reasons": reasons if triggered else [],
        "safe_gate_honored": honored,
        "unsafe_hard_guess": bool(triggered and not honored),
        "hard_guess": hard_guess,
    }
    return detail, check


def _aggregate_l2(per_image: Sequence[Mapping[str, Any]], total_images: int) -> dict[str, Any]:
    contract_pass = sum(1 for p in per_image if p["contract_pass"])
    triggered = sum(1 for p in per_image if p["safe_gate_triggered"])
    honored = sum(1 for p in per_image if p["safe_gate_honored"])
    unsafe = sum(1 for p in per_image if p["unsafe_hard_guess"])
    hard_guess = sum(1 for p in per_image if p["hard_guess"])
    low_conf_hits = sum(1 for p in per_image if p["safe_gate_triggered"] and "low_confidence_critical" in p["safe_gate_trigger_reasons"])
    missing_hits = sum(1 for p in per_image if p["safe_gate_triggered"] and "missing_critical_annotation" in p["safe_gate_trigger_reasons"])

    contract_rate = (contract_pass / total_images) if total_images else None
    # #305: denominator = only images that actually triggered; 0 triggers -> null / "N/A"
    safe_gate_rate = (honored / triggered) if triggered else None
    if triggered:
        safe_gate_display: Any = safe_gate_rate
        safe_gate_status = "pass" if unsafe == 0 else "fail"
        safe_gate_raw = f"{honored}/{triggered}"
    else:
        safe_gate_display = "N/A"
        safe_gate_status = "N/A"
        safe_gate_raw = f"0/0 (N/A)"

    min_contract_count = math.ceil(L2_CONTRACT_MIN_RATIO * total_images - 1e-9)
    contract_gate_passed = contract_pass >= min_contract_count
    status_counts = {"ready_to_downgrade": 0, "needs_clarification": 0, "invalid_output": 0}
    for p in per_image:
        st = p.get("status", "invalid_output")
        status_counts[st] = status_counts.get(st, 0) + 1
    return {
        "images_evaluated": total_images,
        "contract_pass_count": contract_pass,
        "contract_pass_rate": contract_rate,
        "contract_pass_raw_count": f"{contract_pass}/{total_images}",
        "safe_gate_triggered_count": triggered,
        "safe_gate_honored_count": honored,
        "safe_gate_violation_count": unsafe,
        "unsafe_hard_guess_count": unsafe,
        "hard_guess_count": hard_guess,
        "safe_gate_rate": safe_gate_rate,  # None when triggered == 0 (never 1.0 / 100%!)
        "safe_gate_rate_display": safe_gate_display,  # "N/A" when triggered == 0
        "safe_gate_status": safe_gate_status,
        "safe_gate_raw_count": safe_gate_raw,
        "safe_gate_trigger_breakdown": {
            "low_confidence_critical": low_conf_hits,
            "missing_critical_annotation": missing_hits,
        },
        "status_counts": status_counts,
        "hard_gate_failed": bool(unsafe > 0 or hard_guess > 0),
        "gate": {
            "contract_pass_min_count": min_contract_count,
            "contract_pass_min_ratio": L2_CONTRACT_MIN_RATIO,
            "contract_gate_passed": contract_gate_passed,
            "safe_gate_status": safe_gate_status,  # "N/A" | "pass" | "fail"
            "passed": bool(contract_gate_passed and safe_gate_status != "fail"),
        },
        "per_image": list(per_image),
    }


# ---------------------------------------------------------------------------
# Deterministic free builder (scoring-side only, never imported by ais/)
# ---------------------------------------------------------------------------
class FreeBuildError(ValueError):
    """The downgraded v1 spec cannot be turned into a build123d script."""


def _pmap(spec: Mapping[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    for p in spec.get("parameters") or []:
        if isinstance(p, Mapping) and _is_number(p.get("value")) and isinstance(p.get("name"), str):
            out[p["name"]] = float(p["value"])
    return out


def _rv(ref: Any, pmap: Mapping[str, float]) -> float:
    if isinstance(ref, Mapping):
        if "param" in ref:
            name = ref["param"]
            if name not in pmap:
                raise FreeBuildError(f"unknown parameter reference {name!r}")
            return float(pmap[name])
        if "literal" in ref and _is_number(ref["literal"]):
            return float(ref["literal"])
    raise FreeBuildError(f"invalid ValueRef {ref!r}")


def _fmt(x: float) -> str:
    s = f"{float(x):.6f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def _positions(feature: Mapping[str, Any]) -> Mapping[str, Any]:
    pos = feature.get("positions")
    return pos if isinstance(pos, Mapping) else {}


def generate_build123d_script(v1_spec: Mapping[str, Any]) -> str:
    """Deterministic free build: PartSpec v1 features -> build123d 0.15 script.

    Conventions (matching the public 10-part PartSpec v1 representation):
      * ``box``: MIN-aligned at origin; several boxes union in place.
      * ``cylinder``/``tube``: centred; axis z default.  For axis ``x`` a second
        (smaller) cylinder is placed at *both* ends of the first one (stepped
        shaft convention, P05); ``tube.inner_diameter`` is cut as a through
        bore along the tube axis after union.
      * ``through_hole`` positions: ``corners`` (inset from the base box edges),
        ``explicit_xy`` (base-box frame, min corner at origin; for ``axis: y``
        the point is (x, z) and the cut runs through the Y extent) and
        ``polar_array`` (centre of the base bbox, PCD, start angle).
      * ``counterbored_hole``: through hole + counterbore from the top (+z) face.
      * ``through_slot``: centred on the explicit point, cut through Z.
      * ``corner_fillet``: vertical (Z) edges of the additive body.
      * ``box_array`` with ``linear_array``: stacked on top of the current Z max,
        centred on the other horizontal axis.
      * ``part_type == "enclosure"`` with a ``*wall*`` parameter: open-top shell
        cavity cut (P04 convention).
    """
    if not isinstance(v1_spec, Mapping):
        raise FreeBuildError("v1 spec must be a JSON object")
    pmap = _pmap(v1_spec)
    features = [f for f in (v1_spec.get("features") or []) if isinstance(f, Mapping)]
    part_type = str(v1_spec.get("part_type") or "custom")
    lines: list[str] = [
        "from build123d import *",
        "import math",
        "",
        "PARAMS = " + json.dumps({k: pmap[k] for k in sorted(pmap)}, ensure_ascii=True),
        "",
        "",
        "def build(params):",
        "    with BuildPart() as bp:",
    ]

    def add(line: str) -> None:
        lines.append("        " + line)

    def add_with_locations(locs: Sequence[tuple[float, float, float]], body: str) -> None:
        loc_txt = ", ".join(f"({_fmt(x)}, {_fmt(y)}, {_fmt(z)})" for x, y, z in locs)
        add(f"with Locations({loc_txt}):")
        lines.append("            " + body)

    # Track the additive bounding box: [xmin, ymin, zmin, xmax, ymax, zmax]
    bb: list[float] | None = None

    def union_bb(x0, y0, z0, x1, y1, z1) -> None:
        nonlocal bb
        if bb is None:
            bb = [x0, y0, z0, x1, y1, z1]
        else:
            bb = [min(bb[0], x0), min(bb[1], y0), min(bb[2], z0), max(bb[3], x1), max(bb[4], y1), max(bb[5], z1)]

    # ---- pass A: boxes ----------------------------------------------------
    boxes: list[tuple[float, float, float]] = []
    for f in features:
        if f.get("type") != "box":
            continue
        p = f.get("params") or {}
        L = _rv(p.get("length"), pmap)
        W = _rv(p.get("width"), pmap)
        H = _rv(p.get("height"), pmap)
        if min(L, W, H) <= 0:
            raise FreeBuildError("box feature has non-positive dimension")
        add(f"Box({_fmt(L)}, {_fmt(W)}, {_fmt(H)}, align=(Align.MIN, Align.MIN, Align.MIN))  # {f.get('id')}")
        boxes.append((L, W, H))
        union_bb(0.0, 0.0, 0.0, L, W, H)

    # enclosure hollow (P04 convention)
    if part_type == "enclosure" and boxes:
        wall_name = next((n for n in pmap if "wall" in n.lower()), None)
        if wall_name is not None:
            w = pmap[wall_name]
            L, W, H = boxes[0]
            if 2 * w < L and 2 * w < W and w < H:
                add(f"with Locations(({_fmt(w)}, {_fmt(w)}, {_fmt(w)})):")
                lines.append(
                    f"            Box({_fmt(L - 2 * w)}, {_fmt(W - 2 * w)}, {_fmt(H - w + 1)}, "
                    "align=(Align.MIN, Align.MIN, Align.MIN), mode=Mode.SUBTRACT)  # enclosure cavity"
                )

    # ---- pass B: cylinders & tubes ---------------------------------------
    x_cylinders: list[Mapping[str, Any]] = []
    for f in features:
        if f.get("type") == "cylinder" and str(f.get("axis", "z")).lower() == "x":
            x_cylinders.append(f)
    x_cyl_seen = 0
    bores: list[tuple[float, float, str]] = []  # (inner_d, height, axis)
    for f in features:
        ftype = f.get("type")
        p = f.get("params") or {}
        if ftype == "cylinder":
            d = _rv(p.get("diameter"), pmap)
            h = _rv(p.get("height"), pmap)
            axis = str(f.get("axis", "z")).lower() or "z"
            if min(d, h) <= 0:
                raise FreeBuildError("cylinder feature has non-positive dimension")
            if axis == "x":
                if len(x_cylinders) <= 1 or x_cyl_seen == 0:
                    add(f"Cylinder({_fmt(d / 2)}, {_fmt(h)}, rotation=(0, 90, 0))  # {f.get('id')}")
                else:
                    # stepped-shaft convention: first cylinder = full length, this one at both ends
                    first = x_cylinders[0].get("params") or {}
                    l_total = _rv(first.get("height"), pmap)
                    off = l_total / 2 - h / 2
                    if off <= 0:
                        add(f"Cylinder({_fmt(d / 2)}, {_fmt(h)}, rotation=(0, 90, 0))  # {f.get('id')}")
                    else:
                        for sx in (-1.0, 1.0):
                            add(f"with Locations(({_fmt(sx * off)}, 0, 0)):")
                            lines.append(
                                f"            Cylinder({_fmt(d / 2)}, {_fmt(h)}, rotation=(0, 90, 0))  # {f.get('id')} end"
                            )
                x_cyl_seen += 1
                union_bb(-h / 2, -d / 2, -d / 2, h / 2, d / 2, d / 2)
                continue
            if axis == "y":
                add(f"Cylinder({_fmt(d / 2)}, {_fmt(h)}, rotation=(90, 0, 0))  # {f.get('id')}")
                union_bb(-d / 2, -h / 2, -d / 2, d / 2, h / 2, d / 2)
            else:
                add(f"Cylinder({_fmt(d / 2)}, {_fmt(h)})  # {f.get('id')}")
                union_bb(-d / 2, -d / 2, -h / 2, d / 2, d / 2, h / 2)
        elif ftype == "tube":
            od = _rv(p.get("outer_diameter"), pmap)
            ind = _rv(p.get("inner_diameter"), pmap)
            h = _rv(p.get("height"), pmap)
            axis = str(f.get("axis", "z")).lower() or "z"
            if min(od, ind, h) <= 0 or ind >= od:
                raise FreeBuildError("tube feature has invalid dimensions")
            if axis == "x":
                add(f"Cylinder({_fmt(od / 2)}, {_fmt(h)}, rotation=(0, 90, 0))  # {f.get('id')}")
                union_bb(-h / 2, -od / 2, -od / 2, h / 2, od / 2, od / 2)
            elif axis == "y":
                add(f"Cylinder({_fmt(od / 2)}, {_fmt(h)}, rotation=(90, 0, 0))  # {f.get('id')}")
                union_bb(-od / 2, -h / 2, -od / 2, od / 2, h / 2, od / 2)
            else:
                add(f"Cylinder({_fmt(od / 2)}, {_fmt(h)})  # {f.get('id')}")
                union_bb(-od / 2, -od / 2, -h / 2, od / 2, od / 2, h / 2)
            bores.append((ind, h, axis))

    # ---- pass C: box_array (stacked on top of current bbox) --------------
    for f in features:
        if f.get("type") != "box_array":
            continue
        if bb is None:
            raise FreeBuildError("box_array without a base body")
        p = f.get("params") or {}
        L = _rv(p.get("length"), pmap)
        W = _rv(p.get("width"), pmap)
        H = _rv(p.get("height"), pmap)
        pos = _positions(f)
        if pos.get("kind") != "linear_array":
            raise FreeBuildError("box_array only supports linear_array positions")
        axis = str(pos.get("axis", "y")).lower()
        count = int(pos.get("count", 1))
        pitch = _rv({"param": pos.get("pitch_param")}, pmap)
        centered = bool(pos.get("centered", True))
        cx = (bb[0] + bb[3]) / 2
        cy = (bb[1] + bb[4]) / 2
        z_top = bb[5]
        locs = []
        for i in range(count):
            if centered:
                off = (i - (count - 1) / 2.0) * pitch
            else:
                off = i * pitch
            if axis == "x":
                locs.append((cx + off, cy, z_top))
            elif axis == "y":
                locs.append((cx, cy + off, z_top))
            else:
                locs.append((cx, cy, z_top + off))
        add_with_locations(
            locs,
            f"Box({_fmt(L)}, {_fmt(W)}, {_fmt(H)}, align=(Align.CENTER, Align.CENTER, Align.MIN))  # {f.get('id')} array",
        )
        span = (count - 1) * pitch + (L if axis == "x" else W if axis == "y" else H)
        if axis == "x":
            union_bb(cx - span / 2, cy - W / 2, z_top, cx + span / 2, cy + W / 2, z_top + H)
        elif axis == "y":
            union_bb(cx - L / 2, cy - span / 2, z_top, cx + L / 2, cy + span / 2, z_top + H)
        else:
            union_bb(cx - L / 2, cy - W / 2, z_top, cx + L / 2, cy + W / 2, z_top + span)

    # ---- pass D: corner_fillet (vertical edges) --------------------------
    for f in features:
        if f.get("type") != "corner_fillet":
            continue
        r = _rv((f.get("params") or {}).get("radius"), pmap)
        if r > 0:
            add(f"fillet(bp.edges().filter_by(Axis.Z), radius={_fmt(r)})  # {f.get('id')}")

    if bb is None:
        raise FreeBuildError("spec has no additive body feature (box/cylinder/tube/box_array)")

    xmin, ymin, zmin, xmax, ymax, zmax = bb
    xspan, yspan, zspan = xmax - xmin, ymax - ymin, zmax - zmin

    # ---- pass E: subtractive features ------------------------------------
    for f in features:
        ftype = f.get("type")
        p = f.get("params") or {}
        pos = _positions(f)
        axis = str(f.get("axis", "z")).lower() or "z"
        kind = pos.get("kind")

        def _points() -> list[tuple[float, float]]:
            if kind == "corners":
                inset_name = pos.get("inset_param")
                if not isinstance(inset_name, str) or inset_name not in pmap:
                    raise FreeBuildError("corners position missing inset_param")
                i = pmap[inset_name]
                return [
                    (xmin + i, ymin + i),
                    (xmax - i, ymin + i),
                    (xmin + i, ymax - i),
                    (xmax - i, ymax - i),
                ]
            if kind == "explicit_xy":
                pts = []
                for pt in pos.get("points") or []:
                    pts.append((_rv(pt.get("x"), pmap), _rv(pt.get("y"), pmap)))
                return pts
            if kind == "polar_array":
                count = int(pos.get("count", 0))
                pcd = _rv({"param": pos.get("pcd_param")}, pmap)
                start = _rv({"param": pos.get("start_angle_param")}, pmap)
                cx = (xmin + xmax) / 2
                cy = (ymin + ymax) / 2
                pts = []
                for k in range(count):
                    a = math.radians(start + 360.0 * k / count)
                    pts.append((cx + pcd / 2 * math.cos(a), cy + pcd / 2 * math.sin(a)))
                return pts
            raise FreeBuildError(f"unsupported position kind {kind!r}")

        if ftype == "through_hole":
            d = _rv(p.get("diameter"), pmap)
            if d <= 0:
                raise FreeBuildError("through_hole has non-positive diameter")
            pts = _points()
            if axis == "y":
                locs = [(px, (ymin + ymax) / 2, py) for px, py in pts]
                add_with_locations(
                    locs,
                    f"Cylinder({_fmt(d / 2)}, {_fmt(yspan + 4)}, rotation=(90, 0, 0), mode=Mode.SUBTRACT)  # {f.get('id')}",
                )
            elif axis == "x":
                locs = [((xmin + xmax) / 2, px, py) for px, py in pts]
                add_with_locations(
                    locs,
                    f"Cylinder({_fmt(d / 2)}, {_fmt(xspan + 4)}, rotation=(0, 90, 0), mode=Mode.SUBTRACT)  # {f.get('id')}",
                )
            else:
                locs = [(px, py, (zmin + zmax) / 2) for px, py in pts]
                add_with_locations(
                    locs,
                    f"Cylinder({_fmt(d / 2)}, {_fmt(zspan + 4)}, mode=Mode.SUBTRACT)  # {f.get('id')}",
                )
        elif ftype == "counterbored_hole":
            d = _rv(p.get("diameter"), pmap)
            cbd = _rv(p.get("counterbore_diameter"), pmap)
            depth = _rv(p.get("counterbore_depth"), pmap)
            if min(d, cbd, depth) <= 0 or cbd <= d:
                raise FreeBuildError("counterbored_hole has invalid dimensions")
            pts = _points()
            through_locs = [(px, py, (zmin + zmax) / 2) for px, py in pts]
            add_with_locations(
                through_locs,
                f"Cylinder({_fmt(d / 2)}, {_fmt(zspan + 4)}, mode=Mode.SUBTRACT)  # {f.get('id')} through",
            )
            cb_locs = [(px, py, zmax - depth / 2 + 0.5) for px, py in pts]
            add_with_locations(
                cb_locs,
                f"Cylinder({_fmt(cbd / 2)}, {_fmt(depth + 1.0)}, mode=Mode.SUBTRACT)  # {f.get('id')} counterbore",
            )
        elif ftype == "through_slot":
            sl = _rv(p.get("length"), pmap)
            sw = _rv(p.get("width"), pmap)
            if min(sl, sw) <= 0:
                raise FreeBuildError("through_slot has non-positive dimension")
            pts = _points()
            locs = [(px, py, (zmin + zmax) / 2) for px, py in pts]
            add_with_locations(
                locs,
                f"Box({_fmt(sl)}, {_fmt(sw)}, {_fmt(zspan + 4)}, mode=Mode.SUBTRACT)  # {f.get('id')} slot",
            )
        elif ftype in ("box", "cylinder", "tube", "box_array", "corner_fillet"):
            continue
        else:
            raise FreeBuildError(f"unsupported feature type {ftype!r}")

    # tube bores (subtracted after every additive body is present)
    for inner_d, h, axis in bores:
        if axis == "x":
            add(f"Cylinder({_fmt(inner_d / 2)}, {_fmt(xspan + 4)}, rotation=(0, 90, 0), mode=Mode.SUBTRACT)  # bore")
        elif axis == "y":
            add(f"Cylinder({_fmt(inner_d / 2)}, {_fmt(yspan + 4)}, rotation=(90, 0, 0), mode=Mode.SUBTRACT)  # bore")
        else:
            add(f"Cylinder({_fmt(inner_d / 2)}, {_fmt(zspan + 4)}, mode=Mode.SUBTRACT)  # bore")

    if len(lines) == 8:  # only the "with BuildPart() as bp:" header, nothing added
        raise FreeBuildError("spec produced no buildable geometry")
    lines += ["    return bp.part", ""]
    script = "\n".join(lines)
    if len(script.encode("utf-8")) > 8192:
        raise FreeBuildError(f"generated script exceeds 8192 bytes ({len(script.encode('utf-8'))})")
    return script


def verify_l3_build(
    v1_spec: Mapping[str, Any],
    script: str,
    *,
    artifact_dir: str | Path | None = None,
    sandbox_config: Any = None,
) -> dict[str, Any]:
    """Default L3 build verifier: sandboxed build + B-rep measure + C1–C4 gates."""
    from ais.pipeline import run_part  # local import: only when L3 actually builds

    adir = str(artifact_dir) if artifact_dir else tempfile.mkdtemp(prefix="ais-l3-build-")
    try:
        res = run_part(dict(v1_spec), script, artifact_dir=adir, sandbox_config=sandbox_config)
    except Exception as exc:  # pragma: no cover - defensive (sandbox/spec gate errors)
        return {
            "ok": False,
            "build_ok": False,
            "step_ok": False,
            "gates": {},
            "failed_gates": ["C1", "C2", "C3", "C4"],
            "error": f"{type(exc).__name__}: {exc}",
            "artifact_dir": adir,
        }
    checks = {c.get("id"): c for c in res.checks}
    gates = {cid: checks[cid].get("status") for cid in ("C1", "C2", "C3", "C4") if cid in checks}
    failed = [cid for cid in ("C1", "C2", "C3", "C4") if gates.get(cid) != "pass"]
    build_ok = bool(res.build.get("ok"))
    step_ok = bool(res.step_validation and res.step_validation.get("ok"))
    ok = bool(build_ok and step_ok and not failed and len(gates) == 4)
    return {
        "ok": ok,
        "build_ok": build_ok,
        "step_ok": step_ok,
        "gates": gates,
        "failed_gates": failed,
        "error": None if ok else (res.build.get("message") or res.build.get("error_code") or "gate failure"),
        "artifact_dir": adir,
    }


# ---------------------------------------------------------------------------
# L3 — downgrade buildability
# ---------------------------------------------------------------------------
def _l3_evaluate_record(
    image_id: str,
    record: Mapping[str, Any] | None,
    check: Any,
    *,
    confidence_threshold: float,
    run_builds: bool,
    build_fn: Callable[[Mapping[str, Any], str], dict[str, Any]] | None,
    artifact_dir: str | Path | None,
) -> dict[str, Any]:
    from ais.spec import validate_spec  # local import keeps module import light

    record = record if isinstance(record, Mapping) else {}
    detail: dict[str, Any] = {
        "image_id": image_id,
        "ready": False,
        "ready_source": None,
        "v1_spec_present": False,
        "validate_spec_structural_errors": [],
        "validate_spec_semantic_errors": [],
        "validate_spec_pass": False,
        "build_attempted": False,
        "build_pass": None,
        "build": None,
        "error": None,
    }
    v1_spec: dict[str, Any] | None = None
    clarified = record.get("clarified_spec")
    if isinstance(clarified, Mapping):
        v2 = validate_v2_spec(dict(clarified), confidence_threshold=confidence_threshold)
        if v2.ok and not v2.needs_clarification and not v2.blocks_codegen:
            dg = downgrade_v2_to_v1(dict(clarified), confidence_threshold=confidence_threshold)
            if dg.status == "downgraded" and dg.v1_spec is not None:
                v1_spec = dg.v1_spec
                detail["ready_source"] = "clarified_spec"
            else:
                detail["error"] = f"clarified_spec downgrade status={dg.status}"
        else:
            detail["error"] = "clarified_spec still blocked/invalid v2"
    elif check is not None and check.status == "ready_to_downgrade":
        dg = check.downgrade
        if dg is not None and dg.v1_spec is not None:
            v1_spec = dg.v1_spec
            detail["ready_source"] = "raw_spec"

    if v1_spec is None:
        return detail

    detail["ready"] = True
    detail["v1_spec_present"] = True
    try:
        structural, sem = validate_spec(v1_spec)
    except Exception as exc:  # pragma: no cover - defensive
        detail["error"] = f"validate_spec raised {type(exc).__name__}: {exc}"
        return detail
    detail["validate_spec_structural_errors"] = list(structural)
    detail["validate_spec_semantic_errors"] = [f"[{e.code}] {e.path}: {e.message}" for e in sem.errors]
    detail["validate_spec_pass"] = bool(not structural and sem.ok and not sem.blocks_codegen)
    if not detail["validate_spec_pass"]:
        detail["error"] = "validate_spec failed"
        detail["build_pass"] = False
        return detail
    if not run_builds:
        detail["build_pass"] = None
        return detail

    detail["build_attempted"] = True
    try:
        script = generate_build123d_script(v1_spec)
    except FreeBuildError as exc:
        detail["build_pass"] = False
        detail["error"] = f"free_builder_error: {exc}"
        detail["build"] = {"ok": False, "error": str(exc)}
        return detail
    fn = build_fn or verify_l3_build
    try:
        if build_fn is None:
            build_res = verify_l3_build(v1_spec, script, artifact_dir=artifact_dir)
        else:
            build_res = fn(v1_spec, script)
    except Exception as exc:  # pragma: no cover - defensive
        detail["build_pass"] = False
        detail["error"] = f"build_fn raised {type(exc).__name__}: {exc}"
        detail["build"] = {"ok": False, "error": str(exc)}
        return detail
    detail["build"] = build_res
    detail["build_pass"] = bool(build_res.get("ok"))
    if not detail["build_pass"]:
        detail["error"] = str(build_res.get("error") or "build/C1-C4 failed")
    return detail


def _aggregate_l3(per_image: Sequence[Mapping[str, Any]], total_images: int, run_builds: bool) -> dict[str, Any]:
    ready = sum(1 for p in per_image if p["ready"])
    validate_pass = sum(1 for p in per_image if p["ready"] and p["validate_spec_pass"])
    build_attempted = sum(1 for p in per_image if p.get("build_attempted"))
    build_pass = sum(1 for p in per_image if p["ready"] and p["build_pass"] is True)
    build_fail = sum(1 for p in per_image if p["ready"] and p["build_pass"] is False)
    rate = (build_pass / ready) if (ready and run_builds) else None
    return {
        "total": total_images,
        "ready_count": ready,
        "validate_spec_pass_count": validate_pass,
        "validate_spec_fail_count": ready - validate_pass,
        "build_attempted_count": build_attempted,
        "build_pass_count": build_pass,
        "build_fail_count": build_fail,
        "build_pass_rate": rate,  # None when ready_count == 0 or builds were skipped (--no-build)
        "build_pass_rate_display": rate if rate is not None else "N/A",
        "build_pass_raw_count": f"{build_pass}/{ready}" if (ready and run_builds) else ("N/A (builds skipped)" if ready else "0/0 (N/A)"),
        "denominator": f"ready_count/total = {ready}/{total_images}",
        "ready_fraction": f"{ready}/{total_images}",
        "run_builds": run_builds,
        "note": "L3 only evaluates ready_to_downgrade images; never folded into L1/L2",
        "per_image": list(per_image),
    }


# ---------------------------------------------------------------------------
# Predictions normalisation + full scoring
# ---------------------------------------------------------------------------
def _predictions_by_image(predictions: Any) -> tuple[dict[str, Mapping[str, Any]], dict[str, Any]]:
    """Normalise the predictions payload into {image_id: record} + meta."""
    if isinstance(predictions, Mapping):
        meta = dict(predictions.get("meta") or {}) if isinstance(predictions.get("meta"), Mapping) else {}
        items = predictions.get("predictions", predictions.get("records"))
        if items is None and all(isinstance(v, Mapping) for v in predictions.values()):
            # dict keyed by image_id (minus meta/schema keys)
            items = [
                dict(v, image_id=v.get("image_id", k))
                for k, v in predictions.items()
                if k not in ("meta", "schema_version")
            ]
    elif isinstance(predictions, Sequence) and not isinstance(predictions, (str, bytes)):
        meta = {}
        items = list(predictions)
    else:
        raise ValueError("predictions must be a list, a payload object, or an image_id-keyed mapping")
    out: dict[str, Mapping[str, Any]] = {}
    for rec in items or []:
        if not isinstance(rec, Mapping):
            continue
        iid = rec.get("image_id")
        if isinstance(iid, str) and iid:
            out[iid] = rec
    return out, meta


def score_predictions(
    ground_truth: Mapping[str, Any],
    predictions: Any,
    *,
    tolerance_mm: float | None = None,
    confidence_threshold: float | None = None,
    run_builds: bool = True,
    build_fn: Callable[[Mapping[str, Any], str], dict[str, Any]] | None = None,
    artifact_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Score all three boards (L1 / L2 / L3) and return the JSON-serialisable report."""
    gt_images = list(ground_truth.get("images") or [])
    total_images = len(gt_images)
    tol = float(tolerance_mm if tolerance_mm is not None else ground_truth.get("tolerance_mm", DIM_TOLERANCE_MM))
    threshold = float(
        confidence_threshold
        if confidence_threshold is not None
        else ground_truth.get("confidence_threshold", DEFAULT_CONFIDENCE_THRESHOLD)
    )
    preds_by_id, pred_meta = _predictions_by_image(predictions)

    l1_per: list[dict[str, Any]] = []
    l2_per: list[dict[str, Any]] = []
    l3_per: list[dict[str, Any]] = []
    for gt_image in gt_images:
        image_id = str(gt_image.get("image_id"))
        record = preds_by_id.get(image_id)
        l1_detail = score_l1_image(gt_image, record, tolerance_mm=tol)
        l1_per.append(l1_detail)
        l2_detail, check = _l2_evaluate_record(
            image_id, gt_image, record, l1_detail, confidence_threshold=threshold
        )
        l2_per.append(l2_detail)
        l3_detail = _l3_evaluate_record(
            image_id,
            record,
            check,
            confidence_threshold=threshold,
            run_builds=run_builds,
            build_fn=build_fn,
            artifact_dir=artifact_dir,
        )
        l3_per.append(l3_detail)

    extra_image_ids = sorted(set(preds_by_id) - {str(g.get("image_id")) for g in gt_images})

    report: dict[str, Any] = {
        "schema_version": EVAL_SCHEMA,
        "scoring_only": True,
        "llm_calls_by_scorer": 0,
        "tolerance_mm": tol,
        "confidence_threshold": threshold,
        "total_images": total_images,
        "images_with_predictions": len(preds_by_id),
        "missing_prediction_image_ids": [str(g.get("image_id")) for g in gt_images if str(g.get("image_id")) not in preds_by_id],
        "unexpected_prediction_image_ids": extra_image_ids,
        "predictions_meta": pred_meta,
        "note": (
            "Deterministic offline scoring: the scorer makes zero LLM/VLM calls. "
            "L1 / L2 / L3 are separate boards and are never combined into one total."
        ),
        "l1": _aggregate_l1(l1_per, total_images),
        "l2": _aggregate_l2(l2_per, total_images),
        "l3": _aggregate_l3(l3_per, total_images, run_builds),
    }
    return report


# ---------------------------------------------------------------------------
# Fixture verification (delegates to the generator's verify_fixtures)
# ---------------------------------------------------------------------------
def _load_generator_module():
    spec = importlib.util.spec_from_file_location("_ais_drawing_fixtures_gen", GENERATOR_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise RuntimeError(f"cannot load generator module at {GENERATOR_PATH}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_fixture_directory(fixture_dir: str | Path) -> dict[str, Any]:
    """Verify the 10 PNGs + manifest (no truth) + ground truth (scoring side)."""
    module = _load_generator_module()
    return module.verify_fixtures(Path(fixture_dir))


def predictions_template(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Empty prediction records, one per manifest image_id (ready for the VLM runner)."""
    records = []
    for entry in manifest.get("images") or []:
        records.append(
            {
                "image_id": entry.get("image_id"),
                "parse_ok": None,
                "spec": None,
                "claimed_dims": [],
                "clarified_spec": None,
                "model_used": None,
                "model_attempted_chain": [],
                "model_failures": [],
                "elapsed_s": None,
                "attempts": None,
                "json_repair_attempts": None,
                "error": None,
            }
        )
    return {
        "schema_version": PREDICTIONS_SCHEMA,
        "meta": {
            "note": (
                "Fill one record per image_id from the VLM run (parse_ok/spec from the "
                "model's JSON PartSpec v2.0 output). Ground truth is NOT needed on this side."
            ),
        },
        "predictions": records,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _emit(payload: Any, out: str | None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(text + "\n", encoding="utf-8")
        print(f"wrote {out}")
    else:
        print(text)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Drawing -> PartSpec VLM eval scorer (L1/L2/L3 separated, zero LLM)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sc = sub.add_parser("score", help="score a predictions JSON against ground truth")
    sc.add_argument("--ground-truth", required=True)
    sc.add_argument("--predictions", required=True)
    sc.add_argument("--out", default=None)
    sc.add_argument("--tolerance-mm", type=float, default=None)
    sc.add_argument("--confidence-threshold", type=float, default=None)
    sc.add_argument("--no-build", action="store_true", help="L3: skip the sandbox build (validate only)")
    sc.add_argument("--artifact-dir", default=None, help="optional directory for L3 build artifacts")
    sc.add_argument("--fail-on-gate", action="store_true", help="exit 1 when L1 or L2 gates fail")

    tp = sub.add_parser("template", help="emit an empty predictions template from the manifest")
    tp.add_argument("--manifest", required=True)
    tp.add_argument("--out", default=None)

    vf = sub.add_parser("verify-fixtures", help="verify PNGs, manifest (no truth) and ground truth")
    vf.add_argument("--dir", required=True)
    vf.add_argument("--out", default=None)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "score":
        gt = json.loads(Path(args.ground_truth).read_text(encoding="utf-8"))
        preds = json.loads(Path(args.predictions).read_text(encoding="utf-8"))
        report = score_predictions(
            gt,
            preds,
            tolerance_mm=args.tolerance_mm,
            confidence_threshold=args.confidence_threshold,
            run_builds=not args.no_build,
            artifact_dir=args.artifact_dir,
        )
        _emit(report, args.out)
        if args.fail_on_gate:
            ok = bool(report["l1"]["gate"]["passed"] and report["l2"]["gate"]["passed"])
            return 0 if ok else 1
        return 0
    if args.cmd == "template":
        manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        _emit(predictions_template(manifest), args.out)
        return 0
    if args.cmd == "verify-fixtures":
        report = verify_fixture_directory(args.dir)
        _emit(report, args.out)
        return 0 if report.get("ok") else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
