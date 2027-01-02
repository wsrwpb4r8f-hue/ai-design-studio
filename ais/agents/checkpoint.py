"""Checkpoint persistence + integrity checks for the E1 orchestrator.

Layout of a run directory::

    <output_dir>/
      checkpoint.json                 # run state (atomic write after every step)
      plan.json                       # the validated DAG plan
      events.jsonl                    # append-only progress events
      approvals.jsonl                 # append-only red-line audit log
      inputs/sketch.<ext>             # optional uploaded sketch (input copy)
      artifacts/
        steps/<step_id>.json          # per-step output + bb_patch (SHA-256 pinned)
        part.step / part.stl / preview.png / animation.json / ...
        manifest.json                 # File Agent package manifest

Every persisted step output is pinned by SHA-256 in ``checkpoint.json``;
resume re-reads and verifies every step output and artifact before reusing it
(fail-closed with ``CHECKPOINT_CORRUPTED`` on any mismatch).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

from ais.agents.contracts import (
    CHECKPOINT_VERSION,
    ERR_CHECKPOINT_CORRUPTED,
    ERR_CHECKPOINT_NOT_FOUND,
    OrchestrationError,
    _jsonable,
    canonical_json,
    sha256_hex,
)

CHECKPOINT_NAME = "checkpoint.json"
PLAN_NAME = "plan.json"
EVENTS_NAME = "events.jsonl"
APPROVALS_NAME = "approvals.jsonl"
STEPS_DIR = "artifacts/steps"


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def atomic_write_json(path: Path, obj: Any) -> bytes:
    payload = canonical_json(obj).encode("utf-8")
    atomic_write_bytes(path, payload)
    return payload


def checkpoint_path(run_dir: str | os.PathLike[str]) -> Path:
    return Path(run_dir) / CHECKPOINT_NAME


def step_output_rel(step_id: str) -> str:
    return f"{STEPS_DIR}/{step_id}.json"


def write_step_output(run_dir: str | os.PathLike[str], step_id: str, output: dict[str, Any], bb_patch: dict[str, Any]) -> str:
    """Persist step output + blackboard patch; return the SHA-256 of the file bytes."""
    payload = canonical_json({"step_id": step_id, "output": output, "bb_patch": bb_patch}).encode("utf-8")
    path = Path(run_dir) / step_output_rel(step_id)
    atomic_write_bytes(path, payload)
    return sha256_hex(payload)


def read_step_output(run_dir: str | os.PathLike[str], step_id: str, expected_sha256: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read a persisted step output and verify its SHA-256 fingerprint."""
    path = Path(run_dir) / step_output_rel(step_id)
    if not path.is_file():
        raise OrchestrationError(
            ERR_CHECKPOINT_CORRUPTED,
            f"step output file for {step_id!r} is missing",
            step_id=step_id,
            path=step_output_rel(step_id),
        )
    raw = path.read_bytes()
    digest = sha256_hex(raw)
    if digest != expected_sha256:
        raise OrchestrationError(
            ERR_CHECKPOINT_CORRUPTED,
            f"step output for {step_id!r} failed SHA-256 verification",
            step_id=step_id,
            expected=expected_sha256,
            actual=digest,
        )
    try:
        doc = json.loads(raw.decode("utf-8"))
    except Exception:
        raise OrchestrationError(ERR_CHECKPOINT_CORRUPTED, f"step output for {step_id!r} is not valid JSON", step_id=step_id) from None
    return dict(doc.get("output") or {}), dict(doc.get("bb_patch") or {})


def new_checkpoint(run_id: str, plan_dict: dict[str, Any], request_meta: dict[str, Any], *, started_at: float, event_seq: int = 0) -> dict[str, Any]:
    return {
        "checkpoint_version": CHECKPOINT_VERSION,
        "run_id": run_id,
        "status": "pending",
        "plan": plan_dict,
        "request_meta": request_meta,
        "step_order": [],
        "step_results": {},
        "counters": {
            "attempts_used": 0,
            "rework_rounds": 0,
            "step_invocations": {},
            "total_elapsed_ms": 0.0,
            "retry_count": 0,
            "retry_backoff_total_s": 0.0,
        },
        "confirmation": None,
        "event_seq": int(event_seq),
        "started_at": float(started_at),
        "updated_at": float(started_at),
        "error": None,
        "honest_boundaries": {},
    }


def save_checkpoint(run_dir: str | os.PathLike[str], state: Mapping[str, Any], *, max_bytes: int | None = None) -> bytes:
    payload = atomic_write_json(checkpoint_path(run_dir), dict(state))
    if max_bytes is not None and len(payload) > max_bytes:  # pragma: no cover - defensive
        raise OrchestrationError("CHECKPOINT_TOO_LARGE", "checkpoint exceeds the configured byte cap")
    return payload


def load_checkpoint(run_dir: str | os.PathLike[str]) -> dict[str, Any]:
    path = checkpoint_path(run_dir)
    if not path.is_file():
        raise OrchestrationError(ERR_CHECKPOINT_NOT_FOUND, f"no checkpoint found in run directory", path=CHECKPOINT_NAME)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        raise OrchestrationError(ERR_CHECKPOINT_CORRUPTED, "checkpoint.json is not valid JSON", path=CHECKPOINT_NAME) from None
    if not isinstance(data, dict) or data.get("checkpoint_version") != CHECKPOINT_VERSION:
        raise OrchestrationError(ERR_CHECKPOINT_CORRUPTED, "unsupported or malformed checkpoint", path=CHECKPOINT_NAME)
    for key in ("run_id", "plan", "request_meta", "step_order", "step_results", "counters"):
        if key not in data:
            raise OrchestrationError(ERR_CHECKPOINT_CORRUPTED, f"checkpoint missing required field {key!r}", path=CHECKPOINT_NAME)
    return data


def verify_checkpoint_integrity(run_dir: str | os.PathLike[str], state: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Verify every persisted step output + artifact fingerprint.

    Returns ``{step_id: {"output": ..., "bb_patch": ...}}`` for succeeded steps.
    Raises ``OrchestrationError(ERR_CHECKPOINT_CORRUPTED)`` on any mismatch.
    """
    run_path = Path(run_dir)
    step_results = state.get("step_results") or {}
    restored: dict[str, dict[str, Any]] = {}
    for step_id, meta in step_results.items():
        status = meta.get("status")
        if status != "succeeded":
            continue
        expected = str(meta.get("output_sha256") or "")
        if not expected:
            raise OrchestrationError(ERR_CHECKPOINT_CORRUPTED, f"step {step_id!r} marked succeeded without a fingerprint", step_id=step_id)
        output, patch = read_step_output(run_path, step_id, expected)
        restored[step_id] = {"output": output, "bb_patch": patch, "meta": dict(meta)}
    # artifacts: re-hash every recorded file
    for step_id, meta in step_results.items():
        for art in meta.get("artifacts") or []:
            rel = str(art.get("path") or "")
            target = (run_path / rel).resolve()
            try:
                target.relative_to(run_path.resolve())
            except ValueError:
                raise OrchestrationError(
                    ERR_CHECKPOINT_CORRUPTED,
                    f"artifact path {rel!r} escapes the run directory",
                    step_id=step_id,
                    path=rel,
                ) from None
            if not target.is_file():
                raise OrchestrationError(
                    ERR_CHECKPOINT_CORRUPTED,
                    f"artifact {rel!r} pinned by step {step_id!r} is missing",
                    step_id=step_id,
                    path=rel,
                )
            raw = target.read_bytes()
            if sha256_hex(raw) != str(art.get("sha256") or "") or len(raw) != int(art.get("bytes") or -1):
                raise OrchestrationError(
                    ERR_CHECKPOINT_CORRUPTED,
                    f"artifact {rel!r} failed SHA-256/byte verification",
                    step_id=step_id,
                    path=rel,
                )
    return restored


__all__ = [
    "CHECKPOINT_NAME",
    "PLAN_NAME",
    "EVENTS_NAME",
    "APPROVALS_NAME",
    "STEPS_DIR",
    "atomic_write_bytes",
    "atomic_write_json",
    "checkpoint_path",
    "step_output_rel",
    "write_step_output",
    "read_step_output",
    "new_checkpoint",
    "save_checkpoint",
    "load_checkpoint",
    "verify_checkpoint_integrity",
]
