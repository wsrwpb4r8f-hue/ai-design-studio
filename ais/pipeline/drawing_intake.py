"""Drawing intake adapter + zero-LLM replay/mock pipeline wiring.

This module wires the **whole drawing -> 3D** pipeline without any external
LLM/VLM call by default:

    uploaded engineering drawing (PNG/JPEG/WebP bytes)
        -> DrawingIntakeAdapter.extract()   (mode="replay" | "mock" | "live")
        -> prediction normalization + PartSpec v2 contract validation
        -> safe_gate refusal gate  (needs_clarification / blocks_codegen /
           open_questions / low-confidence parameters -> strictly blocked)
        -> ais.pipeline.drawing_to_spec.map_prediction_record()
        -> (ready=false) interactive clarification schema, NO spec_v1 / NO build
        -> (ready=true) untouched ais.spec.validate_spec(v1)
           -> build123d 0.15 sandbox via ais.pipeline.run_part() -> real 3D

Modes
-----
* ``replay`` (DEFAULT, zero external calls): the uploaded image is matched by
  its exact SHA-256 against the persisted public fixtures
  (``predictions-repacked.json`` + ``manifest_public_images.json`` +
  ``safe-gate-predictions.json``).  No fixture is ever guessed by filename.
* ``mock`` (zero external calls): the caller supplies a ``mock_prediction``
  record (contract tests); a request without it fails closed.
* ``live``: **fail-closed unless authorized AND configured**.  The adapter
  itself still defaults to ``enable_live_vlm=False``; the server
  (``ais.server.create_app``) enables it by default.  Live is reachable only
  when authorized (adapter ``enable_live_vlm=True``, server default, or
  ``AIS_DRAWING_ENABLE_LIVE_VLM=1``) and NOT killed by the one-key switch
  ``AIS_ENABLE_LIVE_VLM=0/false/off``, AND a local VLM key is configured
  (``GEMINI_API_KEY`` via the default Gemini provider, an injected
  ``vlm_provider``/``live_adapter``, or a connected ``vlm_client``).  Otherwise
  the adapter raises before any HTTP request is made (403
  ``LIVE_VLM_NOT_AUTHORIZED`` / 503 ``LIVE_VLM_NOT_CONFIGURED``).  This module
  never reads vault secrets and never makes a network call on import.

Zero LLM calls, zero network in replay/mock mode, zero ground-truth peeking
(only the prediction fixtures are read; ``ground_truth_dims.json`` is never
opened by this module).
"""

from __future__ import annotations

import base64
import copy
import hashlib
import importlib.util
import json
import math
import os
import struct
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from ais.llm.vlm_client import (
    DEFAULT_CONFIDENCE_THRESHOLD,
    MAX_IMAGE_BYTES,
    VLM_PROMPT_VERSION_V2_V4,
    VLM_SYSTEM_INSTRUCTION_V2_V4,
    LiveVLMAdapter,
    VLMLiveNotAuthorizedError,
    VLMError,
    VLMImage,
    build_gemini_vlm_provider,
    build_vlm_client,
    check_vlm_output,
    run_vlm_with_one_repair,
    validate_vlm_image,
)
from ais.pipeline.drawing_to_spec import (
    DrawingToSpecResult,
    map_prediction_record,
)
from ais.spec import validate_spec

__all__ = [
    "DRAWING_INTAKE_CONTRACT_VERSION",
    "DRAWING_MODES",
    "DEFAULT_DRAWING_MODE",
    "ENV_FIXTURE_DIR",
    "ENV_ENABLE_LIVE_VLM",
    "ENV_LIVE_VLM_SWITCH",
    "live_vlm_env_switch",
    "DEFAULT_FIXTURE_DIR",
    "DrawingIntakeError",
    "InvalidDrawingModeError",
    "LiveVlmNotAuthorizedError",
    "LiveVlmNotConfiguredError",
    "ReplayFixtureNotFoundError",
    "MockPredictionRequiredError",
    "InvalidMockPredictionError",
    "IntakeResult",
    "DrawingIntakeAdapter",
    "normalize_prediction",
    "prepare_record",
    "evaluate_safe_gate",
    "validate_part_spec_v2",
    "build_spec_v1",
    "run_drawing_pipeline",
    "run_clarification",
    "indexed_mesh_doc_to_stl_bytes",
    "drawing_intake_contract",
]

DRAWING_INTAKE_CONTRACT_VERSION = "ais-drawing-intake-v1"
DRAWING_MODES: tuple[str, ...] = ("replay", "mock", "live")
DEFAULT_DRAWING_MODE = "replay"
ENV_FIXTURE_DIR = "AIS_DRAWING_FIXTURE_DIR"
ENV_ENABLE_LIVE_VLM = "AIS_DRAWING_ENABLE_LIVE_VLM"
#: One-key switch for the server's default-on live VLM mode: 0/false/off is a
#: hard kill switch returning 403 LIVE_VLM_NOT_AUTHORIZED; 1/true/on keeps the
#: server default authorized (the adapter itself still needs enable_live_vlm=True).
ENV_LIVE_VLM_SWITCH = "AIS_ENABLE_LIVE_VLM"
_ENV_SWITCH_OFF = ("0", "false", "off", "no")
_ENV_SWITCH_ON = ("1", "true", "on", "yes")
DEFAULT_FIXTURE_DIR = Path("/workspace/downloads/public-drawing-fixtures-2026-12-31")

_REPO_ROOT = Path(__file__).resolve().parents[2]
_L3_SCRIPT = _REPO_ROOT / "scripts" / "l3_drawing_e2e.py"

_PROVENANCE_LABELS = {
    "drawing": "图纸提取 (drawing)",
    "user_clarification": "人工确认 (user_clarification)",
    "derived": "推导 (derived, 公式见 derived_items)",
}


# ---------------------------------------------------------------------------
# Errors (fail-closed, explicit codes)
# ---------------------------------------------------------------------------
class DrawingIntakeError(RuntimeError):
    """Base error for the drawing intake adapter/pipeline (no request sent)."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "drawing_intake_error",
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = int(status_code)
        self.details = dict(details or {})


class InvalidDrawingModeError(DrawingIntakeError):
    def __init__(self, mode: Any) -> None:
        super().__init__(
            f"invalid drawing intake mode {mode!r}; allowed: {', '.join(DRAWING_MODES)}",
            code="INVALID_DRAWING_MODE",
            status_code=400,
            details={"mode": mode, "allowed_modes": list(DRAWING_MODES)},
        )


class LiveVlmNotAuthorizedError(DrawingIntakeError):
    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            message
            or (
                "live VLM mode is disabled by default (fail-closed): pass enable_live_vlm=True "
                "explicitly or set AIS_DRAWING_ENABLE_LIVE_VLM=1 on the server to authorize it; "
                "no request was sent"
            ),
            code="LIVE_VLM_NOT_AUTHORIZED",
            status_code=403,
            details={"live_vlm_call": False, "real_vlm_connected": False},
        )


class LiveVlmNotConfiguredError(DrawingIntakeError):
    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            message
            or (
                "live VLM mode requested but no local VLM API key/provider is configured "
                "(real_vlm_connected=false); no request was sent"
            ),
            code="LIVE_VLM_NOT_CONFIGURED",
            status_code=503,
            details={"live_vlm_call": False, "real_vlm_connected": False},
        )


class ReplayFixtureNotFoundError(DrawingIntakeError):
    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message, code="REPLAY_FIXTURE_NOT_FOUND", status_code=404, details=details)


class MockPredictionRequiredError(DrawingIntakeError):
    def __init__(self) -> None:
        super().__init__(
            "mock mode requires a caller-supplied mock_prediction record (zero external calls; "
            "the mock contract never invents a prediction from pixels)",
            code="MOCK_PREDICTION_REQUIRED",
            status_code=422,
        )


class InvalidMockPredictionError(DrawingIntakeError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="INVALID_MOCK_PREDICTION", status_code=422)


# ---------------------------------------------------------------------------
# Adapter result
# ---------------------------------------------------------------------------
@dataclass
class IntakeResult:
    mode: str
    source: str  # replay_fixture | mock | live_vlm
    image_id: str
    image_meta: dict[str, Any]
    prediction: dict[str, Any]
    live_vlm_call: bool = False
    real_vlm_connected: bool = False
    model_used: str = ""
    fixture: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)
    #: 留痕：mock+repair_raw_prediction 的修复记录，或 live adapter 的审计结果（含
    #: prompt_sha256 / image_sha256 / attempts / audit_records / error_code 等）；其余模式为 None。
    repair: dict[str, Any] | None = None

    def summary(self) -> dict[str, Any]:
        """Small JSON-safe summary (never includes image bytes)."""
        pred = self.prediction or {}
        spec = pred.get("spec") if isinstance(pred.get("spec"), Mapping) else {}
        return {
            "mode": self.mode,
            "source": self.source,
            "image_id": self.image_id,
            "image": copy.deepcopy(self.image_meta),
            "live_vlm_call": self.live_vlm_call,
            "real_vlm_connected": self.real_vlm_connected,
            "model_used": self.model_used,
            "fixture": copy.deepcopy(self.fixture),
            "repair": copy.deepcopy(self.repair),
            "prediction_flags": {
                "needs_clarification": bool(pred.get("needs_clarification")),
                "blocks_codegen": bool(pred.get("blocks_codegen")),
                "open_questions_count": len(pred.get("open_questions") or []),
                "claimed_dims_count": len(pred.get("claimed_dims") or []),
                "parameters_count": len(spec.get("parameters") or []) if isinstance(spec, Mapping) else 0,
            },
            "notes": list(self.notes),
        }


# ---------------------------------------------------------------------------
# Prediction normalization
# ---------------------------------------------------------------------------
def _question_text(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, Mapping):
        q = item.get("question") or item.get("text")
        if q is not None:
            return str(q)
        return json.dumps(item, ensure_ascii=False, sort_keys=True)
    return str(item)


def _question_strings(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        if value.strip():
            out.append(value)
        return out
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for it in value:
            t = _question_text(it)
            if t and t not in out:
                out.append(t)
    return out


def normalize_prediction(raw: Any) -> dict[str, Any]:
    """Normalize the accepted prediction record shapes into one envelope.

    Accepted shapes:
      * fixture wrapper:  ``{"image_id", "prediction": {..., "spec", "dimensions"}}``
      * adapted record:   ``{"image_id", "spec": {...}, "claimed_dims": [...]}``
      * direct PartSpec v2 object with ``parameters``
      * raw model envelope carrying ``v1_spec.parameters`` (lifted verbatim).
    """
    if not isinstance(raw, Mapping):
        raise InvalidMockPredictionError("prediction record must be a JSON object")
    if isinstance(raw.get("prediction"), Mapping):
        pred = raw["prediction"]
        meta = raw
    else:
        pred = raw
        meta = raw

    spec = pred.get("spec") if isinstance(pred.get("spec"), Mapping) else None
    if spec is None and isinstance(pred.get("parameters"), list):
        spec = pred
    if spec is None and isinstance(pred.get("v1_spec"), Mapping):
        # Raw model JSON sometimes wraps parameters under a v1_spec envelope
        # instead of a PartSpec v2 'spec'. Lift it verbatim without renaming
        # parameters or synthesizing evidence[].
        spec = {
            "schema_version": pred.get("schema_version", "2.0"),
            "input_mode": pred.get("input_mode", "image"),
            "parameters": pred["v1_spec"].get("parameters", []),
        }
    if not isinstance(spec, Mapping):
        raise InvalidMockPredictionError(
            "prediction record must contain a PartSpec v2 'spec' object (or be one itself)"
        )

    dims_raw = pred.get("claimed_dims")
    if not isinstance(dims_raw, Sequence) or isinstance(dims_raw, (str, bytes)):
        dims_raw = pred.get("dimensions")
    if not isinstance(dims_raw, Sequence) or isinstance(dims_raw, (str, bytes)):
        dims_raw = []
    dims = [copy.deepcopy(dict(d)) for d in dims_raw if isinstance(d, Mapping)]

    oq = _question_strings(pred.get("open_questions"))
    for q in _question_strings(spec.get("open_questions")):
        if q not in oq:
            oq.append(q)

    # Keep the raw open_question items (structured dicts or plain strings) so the
    # safe_gate can separate S15 high-confidence confirmation questions (blocking
    # + status=open, no ambiguity reason) from true ambiguity refusals (#382/#384).
    # Already-normalized records carry the authoritative items; preserve them instead
    # of re-deriving from the stringified top-level open_questions list.
    oq_items: list[Any] = []
    existing_items = pred.get("open_questions_items")
    if isinstance(existing_items, Sequence) and not isinstance(existing_items, (str, bytes)):
        for it in existing_items:
            if isinstance(it, Mapping):
                oq_items.append(copy.deepcopy(dict(it)))
            else:
                oq_items.append(str(it))
    else:
        for src in (pred.get("open_questions"), spec.get("open_questions")):
            if isinstance(src, Sequence) and not isinstance(src, (str, bytes)):
                for it in src:
                    if isinstance(it, Mapping):
                        item: Any = copy.deepcopy(dict(it))
                    elif isinstance(it, str):
                        item = it
                    else:
                        item = str(it)
                    if item not in oq_items:
                        oq_items.append(item)

    notes_raw = pred.get("notes")
    if notes_raw is None:
        notes_raw = spec.get("notes")
    if isinstance(notes_raw, list):
        notes = " ".join(str(x) for x in notes_raw if str(x).strip())
    else:
        notes = str(notes_raw or "")

    part_description = pred.get("part_description") or spec.get("part_description") or ""
    image_id = pred.get("image_id") or meta.get("image_id") or "unknown"

    return {
        "image_id": str(image_id),
        "spec": copy.deepcopy(dict(spec)),
        "claimed_dims": dims,
        "dimensions": copy.deepcopy(dims),
        "needs_clarification": bool(
            pred.get("needs_clarification", meta.get("needs_clarification", False))
        ),
        "blocks_codegen": bool(pred.get("blocks_codegen", meta.get("blocks_codegen", False))),
        "open_questions": oq,
        "open_questions_items": oq_items,
        "notes": notes,
        "part_description": str(part_description),
        "model_used": str(meta.get("model_used") or pred.get("model_used") or ""),
        "model_attempted_chain": list(meta.get("model_attempted_chain") or []),
        "model_failures": list(meta.get("model_failures") or []),
    }


def prepare_record(prediction: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Build the record passed to drawing_to_spec / clarification_session.

    Evidence provenance normalization: the repacked Gemini fixtures store an
    **image-level** ``evidence_ref`` (the ``image_id``) on each parameter while
    ``spec.evidence[]`` entries have ids like ``ev_01``.  Such image-level refs
    are remapped positionally to the evidence entry id (recorded verbatim in
    the returned normalization list).  Clearly invalid refs are left untouched
    so the v2 contract check flags them.
    """
    norm = normalize_prediction(prediction)
    spec = copy.deepcopy(norm["spec"])
    ev_list = [e for e in (spec.get("evidence") or []) if isinstance(e, Mapping)]
    ev_ids = [str(e.get("id")) for e in ev_list if e.get("id")]
    ev_images = {str(e.get("image_id")) for e in ev_list if e.get("image_id")}
    normalizations: list[str] = []
    if ev_ids:
        for i, p in enumerate(spec.get("parameters") or []):
            if not isinstance(p, Mapping):
                continue
            er = p.get("evidence_ref")
            if isinstance(er, str) and er in ev_ids:
                continue
            if er is None or er == "" or er == norm["image_id"] or er in ev_images:
                target = ev_ids[i] if i < len(ev_ids) else ev_ids[0]
                p["evidence_ref"] = target
                normalizations.append(
                    f"parameters[{p.get('name')}].evidence_ref: {er!r} -> {target!r} "
                    "(image-level evidence_ref mapped to evidence id by evidence entry order)"
                )
    record = {
        "image_id": norm["image_id"],
        "spec": spec,
        "claimed_dims": copy.deepcopy(norm["claimed_dims"]),
        "dimensions": copy.deepcopy(norm["claimed_dims"]),
        "part_description": norm["part_description"],
        "needs_clarification": norm["needs_clarification"],
        "blocks_codegen": norm["blocks_codegen"],
        "open_questions": list(norm["open_questions"]),
        "notes": norm["notes"],
        "model_used": norm["model_used"],
    }
    return record, normalizations


# ---------------------------------------------------------------------------
# safe_gate refusal gate
# ---------------------------------------------------------------------------
_AMBIGUITY_QUESTION_REASONS = frozenset({"unreadable", "no_scale", "occluded", "ambiguous"})


def _classify_open_questions(
    items: Sequence[Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Split raw open_question items into (ambiguity, S15 confirmation, unclassified).

    * ambiguity: blocking=true, status="open", reason in unreadable/no_scale/occluded/ambiguous
      → true refusal (Path 1, safe_gate_blocked).
    * confirmation: blocking=true, status="open", reason absent/empty (S15 high-confidence
      human confirmation) → Path 2 (needs_confirmation).
    * anything else (plain strings, non-blocking/resolved questions, unknown reason)
      is kept unclassified and fails closed (Path 1).
    """
    ambiguity: list[dict[str, Any]] = []
    confirmation: list[dict[str, Any]] = []
    unclassified: list[str] = []
    for item in items:
        if isinstance(item, Mapping):
            q = dict(item)
            if q.get("blocking") is True and q.get("status") == "open":
                reason = q.get("reason")
                if reason in _AMBIGUITY_QUESTION_REASONS:
                    ambiguity.append(q)
                    continue
                if reason in (None, ""):
                    confirmation.append(q)
                    continue
            unclassified.append(_question_text(q))
        else:
            unclassified.append(_question_text(item))
    return ambiguity, confirmation, unclassified


def evaluate_safe_gate(prediction: Mapping[str, Any]) -> dict[str, Any]:
    """Refusal gate with S15 high-confidence confirmation separated (#382/#384).

    Path 1 — ``safe_gate_blocked`` (``triggered=True``; never enters validate/build),
    triggered by ANY of:
      * explicit ``needs_clarification=true`` / ``blocks_codegen=true`` (including the
        empty-parameters ambiguity refusal from ``check_vlm_output``);
      * ``parameters == []`` (missing/not a list counts as empty);
      * any parameter with ``confidence < 0.80``;
      * any open_question with ``blocking=true``, ``status="open"`` and
        ``reason in {"unreadable","no_scale","occluded","ambiguous"}``;
      * any open_question that is not a structured S15 confirmation item (plain
        strings / non-blocking / unknown reason) — fail-closed, never loosened.

    Path 2 — ``needs_confirmation`` (``triggered=False``, NOT blocked): no Path 1 hit,
    every parameter has ``confidence >= 0.80`` and every open_question is a blocking
    human-confirmation item WITHOUT an ambiguity reason.  The prediction may proceed
    to PartSpec v2 validation / preview, but final status is ``needs_confirmation``
    with ``confirmed=false`` (never pretends the user confirmed).
    """
    norm = normalize_prediction(prediction)
    spec = norm["spec"]
    oq = list(norm["open_questions"])
    items = norm.get("open_questions_items")
    if not isinstance(items, list):
        items = []
        for q in spec.get("open_questions") or []:
            items.append(q if isinstance(q, Mapping) else str(q))
        for s in oq:
            if s not in items:
                items.append(s)

    ambiguity_qs, confirmation_qs, unclassified = _classify_open_questions(items)

    reasons: list[str] = []
    if norm["needs_clarification"]:
        reasons.append("prediction.needs_clarification=true")
    if norm["blocks_codegen"]:
        reasons.append("prediction.blocks_codegen=true")

    params = spec.get("parameters")
    params_list = params if isinstance(params, list) else []
    params_empty = not isinstance(params, list) or len(params) == 0
    if params_empty:
        reasons.append("parameters[] is empty")

    low: list[dict[str, Any]] = []
    for p in params_list:
        if not isinstance(p, Mapping):
            continue
        conf = p.get("confidence")
        if (
            isinstance(conf, (int, float))
            and not isinstance(conf, bool)
            and math.isfinite(float(conf))
            and float(conf) < DEFAULT_CONFIDENCE_THRESHOLD
        ):
            low.append({"name": p.get("name"), "confidence": float(conf)})
    if low:
        reasons.append(
            f"low_confidence_parameters below {DEFAULT_CONFIDENCE_THRESHOLD:.2f}: "
            + ", ".join(f"{x['name']}={x['confidence']}" for x in low)
        )
    if ambiguity_qs:
        reasons.append(
            "blocking open_questions with ambiguity reason: "
            + ", ".join(f"{q.get('id', '?')}={q.get('reason')}" for q in ambiguity_qs)
        )
    if unclassified:
        reasons.append(
            f"open_questions without S15 confirmation shape ({len(unclassified)})"
        )
    # Keep the legacy descriptive reason string for already-blocked predictions
    # (existing callers/tests look for "open_questions non-empty").
    if reasons and oq:
        reasons.append(f"prediction.open_questions non-empty ({len(oq)})")

    triggered = bool(reasons)
    needs_confirmation = (not triggered) and bool(confirmation_qs)
    decision = (
        "safe_gate_blocked"
        if triggered
        else ("needs_confirmation" if needs_confirmation else "pass")
    )
    return {
        "triggered": triggered,
        "decision": decision,
        "status": decision,
        "needs_confirmation": needs_confirmation,
        "needs_clarification": bool(triggered or needs_confirmation),
        "blocks_codegen": bool(triggered or needs_confirmation),
        "reasons": reasons,
        "open_questions": oq,
        "notes": norm["notes"],
        "low_confidence_parameters": low,
        "ambiguity_open_questions": ambiguity_qs,
        "confirmation_open_questions": confirmation_qs,
        "declared_flags": {
            "needs_clarification": norm["needs_clarification"],
            "blocks_codegen": norm["blocks_codegen"],
            "open_questions_count": len(oq),
        },
        "confidence_threshold": DEFAULT_CONFIDENCE_THRESHOLD,
    }


# ---------------------------------------------------------------------------
# PartSpec v2 contract validation (contract layer via check_vlm_output)
# ---------------------------------------------------------------------------
def validate_part_spec_v2(record: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the prediction's PartSpec v2 contract layer (pure, no network).

    Uses the existing ``ais.llm.vlm_client.check_vlm_output`` contract layer
    (schema_version/input_mode/parameters source/confidence/evidence_ref/
    confirmed=false).  The raw model JSON intentionally misses the full v2
    envelope (title/summary/...) — the deterministic L3 mapper fills those and
    the emitted strict v1.0 is validated untouched by ``validate_spec``.  Those
    schema-envelope errors are reported (count/sample) but only contract-layer
    violations block the pipeline (fail-closed).
    """
    spec = record.get("spec")
    image_id = str(record.get("image_id") or "")
    try:
        chk = check_vlm_output(
            spec,
            confidence_threshold=DEFAULT_CONFIDENCE_THRESHOLD,
            expected_image_ids=[image_id] if image_id else None,
        )
    except Exception as exc:  # fail-closed on malformed model output
        return {
            "contract_ok": False,
            "contract_violations": [f"v2_validation_exception: {type(exc).__name__}: {exc}"],
            "normalizations": [],
            "v2_schema_ok": False,
            "v2_schema_errors_count": 0,
            "v2_schema_errors_sample": [],
            "check_status": "invalid_output",
            "needs_clarification": False,
            "blocks_codegen": True,
            "note": "check_vlm_output raised; fail-closed without guessing.",
        }
    return {
        "contract_ok": not chk.contract_violations,
        "contract_violations": list(chk.contract_violations),
        "normalizations": list(chk.normalizations),
        "v2_schema_ok": len(chk.errors) == 0,
        "v2_schema_errors_count": len(chk.errors),
        "v2_schema_errors_sample": list(chk.errors[:5]),
        "check_status": chk.status,
        "needs_clarification": bool(chk.needs_clarification),
        "blocks_codegen": bool(chk.blocks_codegen),
        "note": (
            "Contract layer = VLM output contract (schema_version/input_mode/parameters "
            "source/confidence/evidence_ref/confirmed=false). Raw model JSON omits the full "
            "PartSpec v2 envelope (title/summary/...); the deterministic L3 mapper emits an "
            "enriched v2 and a strict v1.0 that is validated untouched by ais.spec.validate_spec."
        ),
    }


# ---------------------------------------------------------------------------
# build123d 0.15 sandbox build (reuses scripts/l3_drawing_e2e.generate_build123d_script)
# ---------------------------------------------------------------------------
def _load_l3_module():
    spec = importlib.util.spec_from_file_location("ais_l3_drawing_e2e_intake", _L3_SCRIPT)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise RuntimeError(f"cannot load L3 script generator from {_L3_SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _indexed_mesh_summary(mesh: Mapping[str, Any], stl_sha256: str) -> dict[str, Any]:
    return {
        "triangles": mesh.get("triangles"),
        "vertices": mesh.get("vertices"),
        "mesh_volume_mm3": mesh.get("mesh_volume_mm3"),
        "mesh_bbox_mm": mesh.get("mesh_bbox_mm"),
        "stl_bytes": mesh.get("stl_bytes"),
        "stl_sha256": stl_sha256,
    }


def build_spec_v1(
    spec_v1: Mapping[str, Any],
    *,
    build: bool = True,
    sandbox_config: Any | None = None,
    artifact_dir: str | Path | None = None,
    include_stl: bool = True,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """validate_spec(v1) -> build123d 0.15 sandbox -> real bbox/volume/gates/STL."""
    structural, sem = validate_spec(spec_v1)
    validate_ok = bool(not structural and sem.ok and not sem.blocks_codegen)
    out: dict[str, Any] = {
        "validate_spec_ok": validate_ok,
        "validate_spec_structural_errors": list(structural),
        "validate_spec_semantic_errors": [f"[{e.code}] {e.path}: {e.message}" for e in sem.errors],
        "build_pass": False,
        "build_ok": False,
        "step_ok": False,
        "gates": {},
        "bbox_mm": None,
        "volume_mm3": None,
        "solid_count": None,
        "shape_valid": None,
        "shells_manifold": None,
        "script_sha256": None,
        "model_volume_mm3": None,
        "error": None,
        "dry_run": False,
    }
    if not validate_ok:
        out["error"] = "validate_spec failed"
        return out, None

    l3mod = _load_l3_module()
    script = l3mod.generate_build123d_script(spec_v1)
    out["script_sha256"] = hashlib.sha256(script.encode("utf-8")).hexdigest()

    if not build:
        out["dry_run"] = True
        return out, None

    from ais.pipeline import run_part
    from ais.pipeline.clarification_session import stl_to_indexed_mesh
    from ais.sandbox import SandboxConfig

    cfg = sandbox_config or SandboxConfig(wall_seconds=60.0, cpu_seconds=40)
    tmp_ctx = None
    if artifact_dir is None:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="ais-drawing-intake-")
        adir = Path(tmp_ctx.name) / "part"
    else:
        adir = Path(artifact_dir)
    adir.mkdir(parents=True, exist_ok=True)
    try:
        runres = run_part(spec_v1, script, artifact_dir=adir, sandbox_config=cfg)
        build_ok = bool(runres.build.get("ok"))
        step_ok = bool(runres.step_validation and runres.step_validation.get("ok"))
        gates = {str(c.get("id")): c.get("status") for c in runres.checks}
        gate_fail = [cid for cid in ("C1", "C2", "C3", "C4") if gates.get(cid) != "pass"]
        build_pass = bool(build_ok and step_ok and not gate_fail)
        m = runres.measurement or {}
        out.update(
            {
                "build_pass": build_pass,
                "build_ok": build_ok,
                "step_ok": step_ok,
                "gates": gates,
                "bbox_mm": [round(float(x), 6) for x in (m.get("bbox_size") or [])] or None,
                "volume_mm3": round(float(m["volume"]), 6) if m.get("volume") is not None else None,
                "solid_count": m.get("solid_count"),
                "shape_valid": m.get("shape_valid"),
                "shells_manifold": m.get("shells_manifold"),
                "model_volume_mm3": runres.build.get("model_volume"),
                "error": None
                if build_pass
                else (runres.build.get("message") or runres.build.get("error_code") or "gate failure"),
            }
        )
        stl_path = runres.build.get("stl_path")
        if not build_ok or not stl_path:
            return out, None
        stl_bytes = Path(stl_path).read_bytes()
        stl_sha = hashlib.sha256(stl_bytes).hexdigest()
        mesh = stl_to_indexed_mesh(stl_bytes)
        extra: dict[str, Any] = {
            "mesh_summary": _indexed_mesh_summary(mesh, stl_sha),
        }
        if include_stl:
            extra["stl_base64"] = base64.b64encode(stl_bytes).decode("ascii")
        return out, extra
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


# ---------------------------------------------------------------------------
# Re-encoding an indexed mesh (from clarification_session.apply_answers) as STL
# ---------------------------------------------------------------------------
def indexed_mesh_doc_to_stl_bytes(mesh_doc: Mapping[str, Any]) -> bytes:
    """Re-emit a binary STL from the indexed mesh doc (positions + indices).

    The indexed mesh is parsed losslessly from the real sandbox STL
    (``stl_to_indexed_mesh``); this round-trip gives the WebGL viewer an STL
    ArrayBuffer without modifying ``clarification_session``.
    """
    pos = list(mesh_doc.get("positions") or [])
    idx = list(mesh_doc.get("indices") or [])
    n_tri = len(idx) // 3
    if n_tri <= 0 or len(pos) < 9:
        raise ValueError("indexed mesh has no triangles")
    header = b"AI Design Studio indexed mesh -> binary STL (mm)".ljust(80, b" ")
    chunks = [header, struct.pack("<I", n_tri)]
    for t in range(n_tri):
        i0, i1, i2 = idx[3 * t], idx[3 * t + 1], idx[3 * t + 2]
        x0, y0, z0 = pos[3 * i0], pos[3 * i0 + 1], pos[3 * i0 + 2]
        x1, y1, z1 = pos[3 * i1], pos[3 * i1 + 1], pos[3 * i1 + 2]
        x2, y2, z2 = pos[3 * i2], pos[3 * i2 + 1], pos[3 * i2 + 2]
        ux, uy, uz = x1 - x0, y1 - y0, z1 - z0
        vx, vy, vz = x2 - x0, y2 - y0, z2 - z0
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        ln = math.sqrt(nx * nx + ny * ny + nz * nz)
        if ln > 1e-12:
            nx, ny, nz = nx / ln, ny / ln, nz / ln
        else:
            nx = ny = nz = 0.0
        chunks.append(
            struct.pack(
                "<12fH",
                float(nx), float(ny), float(nz),
                float(x0), float(y0), float(z0),
                float(x1), float(y1), float(z1),
                float(x2), float(y2), float(z2),
                0,
            )
        )
    return b"".join(chunks)


# ---------------------------------------------------------------------------
# Adapter (replay / mock / live)
# ---------------------------------------------------------------------------
def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _env_truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def live_vlm_env_switch(env: Mapping[str, str] | None = None) -> bool | None:
    """Parse ``AIS_ENABLE_LIVE_VLM``: True (on) / False (off) / None (unset).

    The server uses this for its default-on resolution and the adapter treats
    ``False`` as a hard kill switch; ``True`` alone does not override an
    explicit adapter ``enable_live_vlm=False``.
    """
    e = os.environ if env is None else env
    raw = str(e.get(ENV_LIVE_VLM_SWITCH, "") or "").strip().lower()
    if raw in _ENV_SWITCH_OFF:
        return False
    if raw in _ENV_SWITCH_ON:
        return True
    return None


def _raw_output_text(value: Any) -> str:
    """Exact raw-output text for mock repair rounds (strings pass through verbatim)."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _maybe_mapping(value: Any) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, Mapping) else None
    return None


def _image_id_from_mapping(value: Any) -> str | None:
    """Best-effort image_id from a record/spec/raw JSON for mock repair wiring."""
    obj = _maybe_mapping(value)
    if obj is None:
        return None
    candidates: list[Mapping[str, Any]] = [obj]
    pred = obj.get("prediction")
    if isinstance(pred, Mapping):
        candidates.append(pred)
    for cand in candidates:
        iid = cand.get("image_id")
        if isinstance(iid, str) and iid.strip() and iid.strip() != "unknown":
            return iid.strip()
    for cand in candidates:
        spec = cand.get("spec") if isinstance(cand.get("spec"), Mapping) else None
        if spec is None and isinstance(cand.get("evidence"), list):
            spec = cand
        if isinstance(spec, Mapping):
            ev = spec.get("evidence")
            if isinstance(ev, Sequence) and not isinstance(ev, (str, bytes)):
                for item in ev:
                    if isinstance(item, Mapping):
                        iid = item.get("image_id")
                        if isinstance(iid, str) and iid.strip() and iid.strip() != "unknown":
                            return iid.strip()
    return None


class DrawingIntakeAdapter:
    """Drawing -> prediction adapter with explicit, fail-closed live opt-in."""

    def __init__(
        self,
        *,
        default_mode: str = DEFAULT_DRAWING_MODE,
        fixture_dir: str | Path | None = None,
        enable_live_vlm: bool = False,
        env: Mapping[str, str] | None = None,
        vlm_client: Any | None = None,
        live_adapter: Any | None = None,
        vlm_provider: Any | None = None,
        live_model_name: str = "injected-provider",
        live_temperature: float = 0.0,
        live_audit_dir: str | Path | None = None,
    ) -> None:
        if default_mode not in DRAWING_MODES:
            raise InvalidDrawingModeError(default_mode)
        self.default_mode = default_mode
        self.fixture_dir = Path(fixture_dir) if fixture_dir else None
        self.enable_live_vlm = bool(enable_live_vlm)
        self.env = env
        self._vlm_client = vlm_client
        # #406：可选的活体 VLM 适配器接线（默认 None，完全不影响 replay/mock/默认 live）。
        self._live_adapter = live_adapter
        self._vlm_provider = vlm_provider
        self._live_model_name = live_model_name
        self._live_temperature = live_temperature
        self._live_audit_dir = Path(live_audit_dir) if live_audit_dir is not None else None
        self._replay_index: dict[str, dict[str, Any]] | None = None

    # -- env helpers -------------------------------------------------------
    def _env(self) -> Mapping[str, str]:
        return os.environ if self.env is None else self.env

    def live_opt_in(self) -> bool:
        """True only with explicit opt-in: constructor flag, env switch, or an
        explicitly provided live adapter that itself has ``enabled=True``.

        ``AIS_ENABLE_LIVE_VLM=0/false/off`` is a hard kill switch: it wins over
        every opt-in and makes ``mode=live`` fail closed with 403
        ``LIVE_VLM_NOT_AUTHORIZED``.  The switch never overrides an explicit
        ``enable_live_vlm=False`` at adapter level (the server resolves its
        default from the switch and passes the boolean in).
        """
        if live_vlm_env_switch(self._env()) is False:
            return False
        if self.enable_live_vlm:
            return True
        if _env_truthy(self._env().get(ENV_ENABLE_LIVE_VLM, "")):
            return True
        return bool(
            self._live_adapter is not None and getattr(self._live_adapter, "enabled", False)
        )

    def _fixture_path(self) -> Path:
        if self.fixture_dir is not None:
            return self.fixture_dir
        env_dir = self._env().get(ENV_FIXTURE_DIR)
        if env_dir:
            return Path(env_dir)
        return DEFAULT_FIXTURE_DIR

    # -- replay index ------------------------------------------------------
    def _build_replay_index(self) -> dict[str, dict[str, Any]]:
        d = self._fixture_path()
        if not d.is_dir():
            raise ReplayFixtureNotFoundError(
                f"replay fixture directory not found: {d.name} (set {ENV_FIXTURE_DIR} or pass fixture_dir)",
                details={"fixture_dir_name": d.name},
            )
        try:
            manifest = json.loads((d / "manifest_public_images.json").read_text(encoding="utf-8"))
            preds_doc = json.loads((d / "predictions-repacked.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ReplayFixtureNotFoundError(
                f"replay fixture manifest/predictions unreadable: {type(exc).__name__}",
                details={"fixture_dir_name": d.name},
            ) from None
        records = {
            str(r.get("image_id")): r
            for r in (preds_doc.get("predictions") or [])
            if isinstance(r, Mapping)
        }
        index: dict[str, dict[str, Any]] = {}
        for img in manifest.get("images") or []:
            if not isinstance(img, Mapping):
                continue
            iid = str(img.get("image_id") or "")
            sha = str(img.get("sha256") or "").lower()
            rec = records.get(iid)
            if not iid or not sha or rec is None:
                continue
            png = d / str(img.get("filename") or "")
            if png.is_file():
                # Trust the manifest sha256 but sanity-check the file bytes exist.
                if _sha256(png.read_bytes()) != sha:
                    continue
            index[sha] = {
                "image_id": iid,
                "filename": str(img.get("filename") or ""),
                "fixture": "predictions-repacked.json",
                "raw": rec,
            }
        sg_path = d / "safe-gate-predictions.json"
        if sg_path.is_file():
            try:
                sg_doc = json.loads(sg_path.read_text(encoding="utf-8"))
            except ValueError:
                sg_doc = {}
            for rec in sg_doc.get("predictions") or []:
                if not isinstance(rec, Mapping):
                    continue
                iid = str(rec.get("image_id") or "")
                png = d / "safe_gate" / f"{iid}.png"
                if iid and png.is_file():
                    index[_sha256(png.read_bytes())] = {
                        "image_id": iid,
                        "filename": png.name,
                        "fixture": "safe-gate-predictions.json",
                        "raw": rec,
                    }
        if not index:
            raise ReplayFixtureNotFoundError(
                "replay fixture directory contains no loadable predictions",
                details={"fixture_dir_name": d.name},
            )
        return index

    def replay_index(self) -> dict[str, dict[str, Any]]:
        if self._replay_index is None:
            self._replay_index = self._build_replay_index()
        return self._replay_index

    # -- extraction --------------------------------------------------------
    def extract(
        self,
        image_bytes: bytes | bytearray,
        *,
        filename: str = "drawing.png",
        content_type: str = "image/png",
        mode: str | None = None,
        mock_prediction: Mapping[str, Any] | str | None = None,
        repair_raw_prediction: Mapping[str, Any] | str | None = None,
        image_meta: Mapping[str, Any] | None = None,
    ) -> IntakeResult:
        m = str(mode or self.default_mode or DEFAULT_DRAWING_MODE).strip().lower()
        if m not in DRAWING_MODES:
            raise InvalidDrawingModeError(m)
        data = bytes(image_bytes)
        if image_meta is None:
            meta = validate_vlm_image(data, content_type, max_image_bytes=MAX_IMAGE_BYTES)
            meta = dict(meta)
            meta["filename"] = filename
            meta["content_type"] = meta.get("mime_type")
        else:
            meta = copy.deepcopy(dict(image_meta))
            meta.setdefault("sha256", _sha256(data))
            meta.setdefault("size_bytes", len(data))
            meta.setdefault("mime_type", content_type)
            meta.setdefault("content_type", meta["mime_type"])
            meta.setdefault("filename", filename)
        if m == "replay":
            return self._extract_replay(data, meta)
        if m == "mock":
            return self._extract_mock(data, meta, mock_prediction, repair_raw_prediction)
        return self._extract_live(data, meta, filename, content_type)

    def _extract_replay(self, data: bytes, meta: dict[str, Any]) -> IntakeResult:
        sha = str(meta.get("sha256") or _sha256(data)).lower()
        index = self.replay_index()
        hit = index.get(sha)
        if hit is None:
            raise ReplayFixtureNotFoundError(
                f"no replay fixture matches uploaded image sha256 {sha[:16]}...; "
                "replay mode is a byte-exact fixture lookup (zero guessing, zero external call)",
                details={"sha256": sha, "fixture_dir_name": self._fixture_path().name},
            )
        prediction = normalize_prediction(hit["raw"])
        prediction["image_id"] = hit["image_id"]
        return IntakeResult(
            mode="replay",
            source="replay_fixture",
            image_id=hit["image_id"],
            image_meta=meta,
            prediction=prediction,
            live_vlm_call=False,
            real_vlm_connected=False,
            model_used=prediction.get("model_used") or "",
            fixture={"file": hit["fixture"], "image_id": hit["image_id"], "filename": hit["filename"]},
            notes=["replay mode: fixture prediction matched by exact image sha256; zero LLM/VLM calls"],
        )

    def _extract_mock(
        self,
        data: bytes,
        meta: dict[str, Any],
        mock_prediction: Mapping[str, Any] | str | None,
        repair_raw_prediction: Mapping[str, Any] | str | None = None,
    ) -> IntakeResult:
        if mock_prediction is None:
            raise MockPredictionRequiredError()
        if repair_raw_prediction is not None:
            return self._extract_mock_with_repair(
                data, meta, mock_prediction, repair_raw_prediction
            )
        payload: Any = mock_prediction
        if isinstance(payload, str):
            text = payload.strip()
            if not text:
                raise MockPredictionRequiredError()
            try:
                payload = json.loads(text)
            except ValueError as exc:
                raise InvalidMockPredictionError(f"mock_prediction is not valid JSON: {exc}") from None
        try:
            prediction = normalize_prediction(payload)
        except InvalidMockPredictionError:
            raise
        except Exception as exc:
            raise InvalidMockPredictionError(f"invalid mock_prediction: {type(exc).__name__}: {exc}") from None
        if not prediction.get("image_id") or prediction["image_id"] == "unknown":
            prediction["image_id"] = f"mock-{str(meta.get('sha256') or _sha256(data))[:12]}"
        prediction["mock"] = True
        return IntakeResult(
            mode="mock",
            source="mock",
            image_id=prediction["image_id"],
            image_meta=meta,
            prediction=prediction,
            live_vlm_call=False,
            real_vlm_connected=False,
            model_used="mock",
            fixture=None,
            notes=["mock mode: caller-supplied mock_prediction; zero LLM/VLM calls"],
        )

    def _extract_mock_with_repair(
        self,
        data: bytes,
        meta: dict[str, Any],
        round1_prediction: Mapping[str, Any] | str,
        round2_prediction: Mapping[str, Any] | str,
    ) -> IntakeResult:
        """Zero-LLM mock mode wired through ``run_vlm_with_one_repair``.

        ``round1_prediction`` / ``round2_prediction`` are the raw model outputs for
        round 1 and the single repair round (PartSpec v2 dicts or raw JSON strings).
        The injected fake ``call_vlm`` serves them in order and records both calls so
        tests can assert the repair round carried the same image / image_id.
        """
        image_id = (
            _image_id_from_mapping(round1_prediction)
            or _image_id_from_mapping(round2_prediction)
            or f"mock-{str(meta.get('sha256') or _sha256(data))[:12]}"
        )
        round1_raw = _raw_output_text(round1_prediction)
        round2_raw = _raw_output_text(round2_prediction)
        calls: list[dict[str, Any]] = []

        def _mock_call_vlm(**kwargs: Any) -> str:
            calls.append(dict(kwargs))
            idx = int(kwargs.get("round_index") or len(calls))
            if idx == 1:
                return round1_raw
            if idx == 2:
                return round2_raw
            raise AssertionError("mock repair loop must never run a round beyond 2")

        image_payload = {
            "filename": meta.get("filename"),
            "mime_type": meta.get("mime_type") or meta.get("content_type"),
            "sha256": str(meta.get("sha256") or _sha256(data)),
            "size_bytes": int(meta.get("size_bytes") or len(data)),
        }
        # #402：v2-v4 提示词（含 R-V5）+ 语义门禁 + 单预算合并修复。
        repair_result = run_vlm_with_one_repair(
            _mock_call_vlm,
            image_id=image_id,
            image_payload=image_payload,
            image_bytes=data,
            max_repairs=1,
            system_instruction=VLM_SYSTEM_INSTRUCTION_V2_V4,
            prompt_version=VLM_PROMPT_VERSION_V2_V4,
        )
        final_check = repair_result.final_check
        final_spec = final_check.spec
        failed = not repair_result.valid_clean
        if isinstance(final_spec, Mapping):
            spec_obj: dict[str, Any] = copy.deepcopy(dict(final_spec))
        else:
            spec_obj = {
                "schema_version": "2.0",
                "input_mode": "image",
                "evidence": [],
                "parameters": [],
                "constraints": [],
                "features": [],
                "assumptions": [],
                "open_questions": [],
            }
        # Correction 2: never invent a competing status here. Failed/refused repair
        # results set fail-closed flags only; drawing_intake's safe_gate owns ``status``.
        pred_obj: dict[str, Any] = {
            "image_id": image_id,
            "spec": spec_obj,
            "claimed_dims": [],
            "dimensions": [],
            "needs_clarification": bool(failed),
            "blocks_codegen": bool(failed),
            "open_questions": [],
            "notes": (
                f"mock repair loop: repair_rounds={repair_result.repair_rounds} "
                f"repaired_ok={repair_result.repaired_ok} "
                f"ambiguity_refusal={repair_result.ambiguity_refusal} "
                f"semantic_blocking="
                f"{(repair_result.final_semantic_report.blocking_count if repair_result.final_semantic_report is not None else 0)}"
            ),
            "model_used": "mock",
        }
        prediction = normalize_prediction(pred_obj)
        prediction["mock"] = True
        notes = [
            "mock mode: caller-supplied mock_prediction + repair_raw_prediction; "
            "zero LLM/VLM calls; run_vlm_with_one_repair wired with injected fake call_vlm"
        ]
        if failed:
            notes.append(
                "repair loop did not produce a clean valid PartSpec v2 output → fail-closed flags set; "
                "final status is owned solely by drawing_intake's safe_gate mapping"
            )
        return IntakeResult(
            mode="mock",
            source="mock",
            image_id=image_id,
            image_meta=meta,
            prediction=prediction,
            live_vlm_call=False,
            real_vlm_connected=False,
            model_used="mock",
            fixture=None,
            notes=notes,
            repair=repair_result.to_dict(),
        )

    def _extract_live_with_adapter(
        self,
        data: bytes,
        meta: dict[str, Any],
        filename: str,
        content_type: str,
        *,
        adapter: Any | None = None,
    ) -> IntakeResult:
        """#406 injectable LiveVLMAdapter wiring (no implicit network/fallback)."""
        image_id = f"upload-{str(meta.get('sha256') or _sha256(data))[:12]}"
        if adapter is None:
            adapter = self._live_adapter
        if adapter is None:
            adapter = LiveVLMAdapter(
                enabled=True,
                provider=self._vlm_provider,
                model_name=self._live_model_name,
                temperature=self._live_temperature,
                audit_dir=self._live_audit_dir,
                env=self.env,
            )
        if not bool(getattr(adapter, "enabled", False)):
            raise LiveVlmNotAuthorizedError(
                "live VLM adapter is disabled (enabled=False); fail-closed with zero provider calls"
            )
        image_payload = {
            "filename": meta.get("filename") or filename,
            "mime_type": meta.get("mime_type") or meta.get("content_type") or content_type,
            "sha256": str(meta.get("sha256") or _sha256(data)),
            "size_bytes": int(meta.get("size_bytes") or len(data)),
        }
        try:
            live_result = adapter.run(
                data,
                image_id=image_id,
                image_payload=image_payload,
                audit_dir=self._live_audit_dir,
            )
        except VLMLiveNotAuthorizedError as exc:
            raise LiveVlmNotAuthorizedError(str(exc)) from None
        except VLMError as exc:
            raise DrawingIntakeError(
                f"live VLM adapter failed ({getattr(exc, 'code', 'live_vlm_error')}): "
                f"{type(exc).__name__}",
                code="LIVE_VLM_PROVIDER_ERROR",
                status_code=502,
                details={
                    "live_vlm_call": True,
                    "error_code": getattr(exc, "code", "live_vlm_error"),
                    "blocks_codegen": True,
                },
            ) from None
        final_check = getattr(live_result, "final_check", None)
        final_spec = getattr(live_result, "final_spec", None)
        if final_spec is None and final_check is not None:
            final_spec = final_check.spec
        failed = not bool(live_result.valid_clean)
        if isinstance(final_spec, Mapping):
            spec_obj: dict[str, Any] = copy.deepcopy(dict(final_spec))
        else:
            spec_obj = {
                "schema_version": "2.0",
                "input_mode": "image",
                "evidence": [],
                "parameters": [],
                "constraints": [],
                "features": [],
                "assumptions": [],
                "open_questions": [],
            }
        note = (
            f"live adapter: status={live_result.status} "
            f"repair_rounds={live_result.repair_rounds} "
            f"repaired_ok={live_result.repaired_ok} "
            f"valid_clean={live_result.valid_clean} "
            f"ambiguity_refusal={live_result.ambiguity_refusal} "
            f"call_count={live_result.call_count}"
        )
        if getattr(live_result, "error_code", None):
            note += f" error_code={live_result.error_code}"
        # Fail-closed flags only; final status is owned solely by safe_gate mapping.
        pred_obj: dict[str, Any] = {
            "image_id": image_id,
            "spec": spec_obj,
            "claimed_dims": [],
            "dimensions": [],
            "needs_clarification": bool(failed),
            "blocks_codegen": bool(failed),
            "open_questions": [],
            "notes": note,
            "model_used": live_result.model_name,
        }
        prediction = normalize_prediction(pred_obj)
        notes = [
            "live mode was explicitly authorized and an injected VLM provider was used "
            "(LiveVLMAdapter: v2-v4 prompt, single repair budget, fail-closed, audit)"
        ]
        if failed:
            notes.append(
                "live adapter did not produce a clean valid PartSpec v2 output → fail-closed "
                "flags set; final status is owned solely by drawing_intake's safe_gate mapping"
            )
        return IntakeResult(
            mode="live",
            source="live_vlm",
            image_id=image_id,
            image_meta=meta,
            prediction=prediction,
            live_vlm_call=True,
            real_vlm_connected=True,
            model_used=live_result.model_name,
            fixture=None,
            notes=notes,
            repair=live_result.to_dict(),
        )

    def _extract_live(
        self,
        data: bytes,
        meta: dict[str, Any],
        filename: str,
        content_type: str,
    ) -> IntakeResult:
        if not self.live_opt_in():
            raise LiveVlmNotAuthorizedError()
        if self._live_adapter is not None or self._vlm_provider is not None:
            return self._extract_live_with_adapter(data, meta, filename, content_type)
        client = (
            self._vlm_client
            if self._vlm_client is not None
            else build_vlm_client(env=self.env)
        )
        cfg = getattr(client, "config", None)
        connected = bool(getattr(client, "real_vlm_connected", False))
        key_ok = bool(getattr(cfg, "key_configured", connected))
        if not connected or not key_ok:
            raise LiveVlmNotConfiguredError()
        # Default production path: local Gemini key → default Gemini provider →
        # LiveVLMAdapter(enabled=True) with v2-v4 prompt, strict checks, single
        # merged repair budget, VLMAuditRecord and full redaction.
        gemini_provider = build_gemini_vlm_provider(client=client, env=self.env)
        if gemini_provider is not None:
            default_adapter = LiveVLMAdapter(
                enabled=True,
                provider=gemini_provider,
                model_name=str(getattr(cfg, "model", "") or gemini_provider.model_name),
                temperature=float(getattr(cfg, "temperature", 0.0) or 0.0),
                audit_dir=self._live_audit_dir,
                env=self.env,
            )
            return self._extract_live_with_adapter(
                data, meta, filename, content_type, adapter=default_adapter
            )
        image_id = f"upload-{str(meta.get('sha256') or _sha256(data))[:12]}"
        vimg = VLMImage(
            data,
            mime_type=str(meta.get("mime_type") or content_type or "image/png"),
            image_id=image_id,
            view_type="dimensioned_photo",
            filename=filename,
        )
        try:
            result = client.recognize(vimg)
        except VLMError as exc:
            raise DrawingIntakeError(
                f"live VLM call failed ({getattr(exc, 'code', 'vlm_error')}): {type(exc).__name__}",
                code="VLM_LIVE_CALL_FAILED",
                status_code=502,
                details={"vlm_code": getattr(exc, "code", "vlm_error")},
            ) from None

        spec = getattr(result, "spec", None)
        oq: list[str] = []
        for q in getattr(result, "clarification_questions", []) or []:
            txt = getattr(q, "question", None)
            if txt is None and isinstance(q, Mapping):
                txt = q.get("question")
            if txt:
                oq.append(str(txt))
        pred_obj = {
            "image_id": image_id,
            "spec": spec if isinstance(spec, Mapping) else {"schema_version": "2.0", "parameters": []},
            "dimensions": [],
            "needs_clarification": bool(getattr(result, "needs_clarification", False)),
            "blocks_codegen": bool(getattr(result, "blocks_codegen", True)),
            "open_questions": oq,
            "notes": f"live VLM result status={getattr(result, 'status', '')}",
            "model_used": str(getattr(result, "model_used", "") or getattr(result, "model", "") or ""),
        }
        prediction = normalize_prediction(pred_obj)
        return IntakeResult(
            mode="live",
            source="live_vlm",
            image_id=image_id,
            image_meta=meta,
            prediction=prediction,
            live_vlm_call=True,
            real_vlm_connected=True,
            model_used=prediction.get("model_used") or "",
            fixture=None,
            notes=["live mode was explicitly authorized and a local VLM key was configured"],
        )


# ---------------------------------------------------------------------------
# Unified pipeline runner (extract -> ... -> build)
# ---------------------------------------------------------------------------
def _provenance_from_spec_v2(spec_v2: Mapping[str, Any]) -> dict[str, Any]:
    prov = spec_v2.get("provenance") or {}
    return {
        "drawing": list(prov.get("drawing") or []),
        "user_clarification": list(prov.get("user_clarification") or []),
        "derived": list(prov.get("derived") or []),
        "labels": dict(prov.get("labels") or _PROVENANCE_LABELS),
    }


def run_drawing_pipeline(
    intake: IntakeResult,
    *,
    build: bool = True,
    sandbox_config: Any | None = None,
    artifact_dir: str | Path | None = None,
    include_stl: bool = True,
) -> dict[str, Any]:
    """Run the full pipeline on one adapter result and return a JSON-safe dict."""
    norm = normalize_prediction(intake.prediction)
    repair_meta = copy.deepcopy(intake.repair) if isinstance(intake.repair, Mapping) else None
    stages: dict[str, str] = {
        "adapter": intake.mode,
        "safe_gate": "not_run",
        "part_spec_v2_validation": "not_run",
        "drawing_to_spec": "not_run",
        "validate_spec": "not_run",
        "build123d_sandbox": "not_run",
    }
    out: dict[str, Any] = {
        "ok": True,
        "contract_version": DRAWING_INTAKE_CONTRACT_VERSION,
        "mode": intake.mode,
        "source": intake.source,
        "live_vlm_call": bool(intake.live_vlm_call),
        "real_vlm_connected": bool(intake.real_vlm_connected),
        "model_used": intake.model_used,
        "fixture": copy.deepcopy(intake.fixture),
        "image": copy.deepcopy(intake.image_meta),
        "image_id": norm["image_id"],
        "status": None,
        "ready": False,
        "confirmed": False,
        "safe_gate": None,
        "part_spec_v2_validation": None,
        "geometry_family": None,
        "open_questions": [],
        "clarification": None,
        "spec_v2": None,
        "spec_v1": None,
        "derived_items": [],
        "provenance": None,
        "build": None,
        "mesh": None,
        "stl_base64": None,
        "stages": stages,
        "notes": list(intake.notes),
        "repair": repair_meta,
        "repair_rounds": int(repair_meta.get("repair_rounds", 0)) if repair_meta else 0,
        "repaired_ok": bool(repair_meta.get("repaired_ok", False)) if repair_meta else False,
    }

    # 1) safe_gate refusal gate (before any validation / mapping / build)
    sg = evaluate_safe_gate(norm)
    out["safe_gate"] = sg
    if sg["triggered"]:
        stages["safe_gate"] = "blocked"
        out["status"] = "safe_gate_blocked"
        out["ready"] = False
        out["open_questions"] = list(sg["open_questions"])
        out["notes"].append(
            "safe_gate 拒猜拦截：needs_clarification/blocks_codegen/open_questions 原样保留；"
            "未调用 PartSpec v2 校验 / drawing_to_spec / validate_spec / build123d，无 spec_v1、无 3D。"
        )
        return out
    needs_confirmation = bool(sg.get("needs_confirmation"))
    stages["safe_gate"] = "needs_confirmation" if needs_confirmation else "pass"

    # 2) PartSpec v2 contract validation on the normalized prediction record
    record, ev_norms = prepare_record(norm)
    v2 = validate_part_spec_v2(record)
    v2["evidence_ref_normalizations"] = ev_norms
    out["part_spec_v2_validation"] = v2
    if not v2["contract_ok"]:
        stages["part_spec_v2_validation"] = "contract_violations"
        out["status"] = "v2_contract_failed"
        out["ready"] = False
        out["open_questions"] = list(v2["contract_violations"])
        out["notes"].append(
            "PartSpec v2 合同层校验未通过 → fail-closed：不进入 drawing_to_spec / validate_spec / build123d。"
        )
        return out
    stages["part_spec_v2_validation"] = "contract_ok"

    # 3) generic deterministic mapper + strict uniqueness gate
    res: DrawingToSpecResult = map_prediction_record(record)
    out["geometry_family"] = res.geometry_family
    out["spec_v2"] = res.spec_v2
    out["derived_items"] = res.derived_items
    out["provenance"] = _provenance_from_spec_v2(res.spec_v2)
    out["open_questions"] = list(res.open_questions)
    if not res.ready or res.spec_v1 is None:
        stages["drawing_to_spec"] = "not_ready"
        out["status"] = "needs_confirmation" if needs_confirmation else "needs_clarification"
        out["ready"] = False
        try:
            from ais.pipeline.clarification_session import build_clarification_schema

            schema = build_clarification_schema(record)
            out["clarification"] = {
                "schema": schema,
                "controls": schema["controls"],
                "readiness_policy": schema["readiness_policy"],
            }
        except Exception as exc:  # pragma: no cover - defensive
            out["clarification"] = None
            out["notes"].append(f"clarification schema unavailable: {type(exc).__name__}: {exc}")
        out["notes"].append(
            "drawing_to_spec 唯一性门禁返回 ready=false → 严格拦在待澄清；无 spec_v1，未进入建模/沙箱，无 3D。"
        )
        return out
    stages["drawing_to_spec"] = "ready"

    if needs_confirmation:
        # Path 2 — S15 high-confidence human confirmation pending: v2 validation and
        # drawing_to_spec preview are allowed, but confirmed stays False and the
        # pipeline never enters the validate_spec sandbox / build123d modeling.
        out["spec_v1"] = res.spec_v1
        out["status"] = "needs_confirmation"
        out["ready"] = False
        out["confirmed"] = False
        out["notes"].append(
            "S15 高置信待人工确认（confirmed=false）：已通过 safe_gate 与 v2 结构校验并生成预览；"
            "未进入 validate_spec 沙箱 / build123d 建模。"
        )
        return out

    # 4) ready: untouched validate_spec(v1) -> build123d 0.15 sandbox
    build_out, extra = build_spec_v1(
        res.spec_v1,
        build=build,
        sandbox_config=sandbox_config,
        artifact_dir=artifact_dir,
        include_stl=include_stl,
    )
    out["spec_v1"] = res.spec_v1
    out["build"] = build_out
    stages["validate_spec"] = "pass" if build_out["validate_spec_ok"] else "fail"
    if not build_out["validate_spec_ok"]:
        out["status"] = "invalid_spec_v1"
        out["ready"] = False
        out["notes"].append("validate_spec(v1) 未通过 → 不进入 build123d 沙箱。")
        return out
    if not build:
        stages["build123d_sandbox"] = "not_run"
        out["status"] = "ready_dryrun"
        out["ready"] = True
        return out
    if extra:
        out["mesh"] = copy.deepcopy(extra["mesh_summary"])
        out["stl_base64"] = extra.get("stl_base64")
    if build_out.get("build_pass"):
        stages["build123d_sandbox"] = "pass"
        out["status"] = "ready"
        out["ready"] = True
    else:
        stages["build123d_sandbox"] = "fail"
        out["status"] = "build_failed"
        out["ready"] = False
        out["notes"].append(f"build123d 沙箱构建/门禁失败：{build_out.get('error')}")
    return out


# ---------------------------------------------------------------------------
# Clarification completion (delegates to clarification_session.apply_answers)
# ---------------------------------------------------------------------------
def run_clarification(
    record: Mapping[str, Any],
    answers: Mapping[str, Any] | None,
    *,
    build: bool = True,
    sandbox_config: Any | None = None,
    artifact_dir: str | Path | None = None,
    include_stl: bool = True,
) -> dict[str, Any]:
    """Apply user answers via ``clarification_session.apply_answers`` (real build)."""
    from ais.pipeline.clarification_session import apply_answers

    outcome = apply_answers(
        record,
        answers,
        build=build,
        sandbox_config=sandbox_config,
        artifact_dir=artifact_dir,
    )
    stl_b64: str | None = None
    mesh_summary: dict[str, Any] | None = None
    if outcome.get("mesh"):
        mesh_doc = outcome["mesh"]
        mesh_summary = copy.deepcopy(outcome.get("mesh_summary"))
        if include_stl:
            stl_b64 = base64.b64encode(indexed_mesh_doc_to_stl_bytes(mesh_doc)).decode("ascii")
    return {
        "ok": True,
        "status": outcome.get("status"),
        "ready": bool(outcome.get("ready")),
        "family": outcome.get("family"),
        "readiness_policy": outcome.get("readiness_policy"),
        "answers": outcome.get("answers"),
        "answered_control_ids": outcome.get("answered_control_ids"),
        "remaining_control_ids": outcome.get("remaining_control_ids"),
        "total_controls": outcome.get("total_controls"),
        "answered_count": outcome.get("answered_count"),
        "remaining_count": outcome.get("remaining_count"),
        "open_questions": outcome.get("open_questions"),
        "provenance": outcome.get("provenance"),
        "parameters": outcome.get("parameters"),
        "derived_items": outcome.get("derived_items"),
        "spec_v2": outcome.get("spec_v2"),
        "spec_v1": outcome.get("spec_v1"),
        "build": outcome.get("build"),
        "mesh_summary": mesh_summary,
        "stl_base64": stl_b64,
        "notes": outcome.get("notes"),
        "mapper_ready_with_current_answers": outcome.get("mapper_ready_with_current_answers"),
        "dropped_params": outcome.get("dropped_params"),
    }


# ---------------------------------------------------------------------------
# Contract metadata (for GET /api/v2/drawing/contract)
# ---------------------------------------------------------------------------
def drawing_intake_contract(
    *,
    live_vlm_enabled: bool = False,
    default_mode: str = DEFAULT_DRAWING_MODE,
    live_vlm_enabled_by_default: bool = False,
) -> dict[str, Any]:
    return {
        "contract_version": DRAWING_INTAKE_CONTRACT_VERSION,
        "default_mode": default_mode,
        "modes": list(DRAWING_MODES),
        "zero_external_calls_by_default": True,
        "live_vlm_enabled": bool(live_vlm_enabled),
        "live_vlm_enabled_by_default": bool(live_vlm_enabled_by_default),
        "live_vlm_opt_in": (
            "live mode is enabled by default on the server; disable with "
            "enable_live_vlm=False or AIS_ENABLE_LIVE_VLM=0/false/off (403 "
            "LIVE_VLM_NOT_AUTHORIZED). A local VLM key (GEMINI_API_KEY via the default "
            "Gemini provider, or an injected vlm_provider/vlm_client) must be configured; "
            "otherwise mode=live fails closed (503 LIVE_VLM_NOT_CONFIGURED) without any "
            "HTTP request"
        ),
        "mode_semantics": {
            "replay": (
                "zero-LLM: uploaded image bytes matched by exact sha256 against the persisted "
                "public fixtures (predictions-repacked.json + manifest_public_images.json + "
                "safe-gate-predictions.json)"
            ),
            "mock": "zero-LLM: caller-supplied mock_prediction record (contract tests)",
            "live": (
                "fail-closed unless authorized (server default on, killable via "
                "AIS_ENABLE_LIVE_VLM=0/false/off) AND a local VLM key/provider exists"
            ),
        },
        "endpoints": [
            {"method": "GET", "path": "/api/v2/drawing/contract"},
            {"method": "POST", "path": "/api/v2/drawing/extract"},
            {"method": "POST", "path": "/api/v2/drawing/clarify"},
            {"method": "GET", "path": "/api/v2/drawing/sessions/{session_id}"},
        ],
        "extract_request": {
            "content_types": ["multipart/form-data", "application/json"],
            "multipart_fields": {
                "file": "PNG/JPEG/WebP engineering drawing (required)",
                "mode": "replay (default) | mock | live",
                "mock_prediction": "JSON string of a prediction record (mock mode only)",
                "repair_raw_prediction": "JSON string/dict of the single repair-round raw output (mock mode only)",
                "build": "1 (default) | 0 (dry-run: validate_spec only, no sandbox build)",
                "include_stl": "1 (default) | 0",
            },
            "json_fields": {
                "filename": "string",
                "content_type": "image/png | image/jpeg | image/webp",
                "image_base64": "standard base64 (no data: prefix)",
                "mode": "replay (default) | mock | live",
                "mock_prediction": "prediction record object or JSON string (mock mode only)",
                "repair_raw_prediction": "single repair-round raw output object or JSON string (mock mode only)",
                "build": "boolean (default true)",
                "include_stl": "boolean (default true)",
            },
        },
        "clarify_request": {
            "content_type": "application/json",
            "fields": {
                "session_id": "session id returned by /extract",
                "answers": "{control_id: answer} — omitted controls stay unanswered (ready=false)",
                "build": "boolean (default true)",
                "include_stl": "boolean (default true)",
            },
        },
        "mock_prediction_shape": {
            "image_id": "string",
            "spec": "PartSpec v2 object (schema_version, input_mode, evidence[], parameters[], ...)",
            "claimed_dims": "optional list of dimension annotations [{label, value_mm, unit, kind, count}]",
            "needs_clarification": "optional bool",
            "blocks_codegen": "optional bool",
            "open_questions": "optional list[str]",
            "prediction": "optional nested wrapper (fixture shape) alternatively containing spec/dimensions",
        },
        "statuses": [
            "ready",
            "ready_dryrun",
            "needs_confirmation",
            "needs_clarification",
            "safe_gate_blocked",
            "v2_contract_failed",
            "invalid_spec_v1",
            "build_failed",
        ],
        "clarification_statuses": [
            "incomplete",
            "clarified_ready",
            "clarified_ready_dryrun",
            "rejected_by_mapper",
            "invalid_spec",
            "build_failed",
        ],
        "stages": [
            "adapter",
            "safe_gate",
            "part_spec_v2_validation",
            "drawing_to_spec",
            "validate_spec",
            "build123d_sandbox",
        ],
        "disclaimer": (
            "Local pipeline: uploaded drawing -> adapter (replay/mock; live only when explicitly "
            "authorized) -> PartSpec v2 contract validation -> safe_gate refusal gate -> "
            "drawing_to_spec -> interactive clarification -> untouched validate_spec -> real "
            "build123d 0.15 sandbox 3D. Zero LLM/VLM external calls in replay/mock mode."
        ),
    }
