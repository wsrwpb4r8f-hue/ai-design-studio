#!/usr/bin/env python3
"""Phase 2.5 W5 — offline eval-readiness runway (public 10 + private held-out).

Pure offline, read-only, stdlib-only helper for the Phase 1 benchmark lanes:

  * ``build_public_manifest(public_dir)``  — deterministic SHA-256 manifest of
    the public 10-part fixture set (``id``, ``relpath``, ``sha256``, ``bytes``),
    validating that exactly 10 parts are present (each part = ``<ID>.json`` +
    ``scripts/<ID>.py``; shared ``prompts.json`` / ``param_edits.json`` are
    included when present).
  * ``build_heldout_manifest(heldout_dir)`` — STRICT ZERO-LEAK manifest of a
    private held-out directory living OUTSIDE the repository. Only file bytes
    are hashed (``sha256`` / ``bytes``) and counted; nothing is decoded or
    parsed, and the returned/serialized structure never contains prompt text,
    titles, summaries, parameter values or any other content field.
  * ``assert_no_heldout_leak(report_dict, secret_snippets)`` — detector that
    refuses to let a secret snippet appear anywhere in a report/manifest.
  * ``verify_manifest_integrity(dir_path, expected_manifest)`` — structured
    integrity verdict: ``ok`` + ``missing`` / ``extra`` / ``mismatched``.
  * ``summarize_two_rates(results)`` — raw-count two-rate summary (public and
    held-out reported SEPARATELY, never combined): ``first_pass`` (x/10),
    ``post_repair`` (y/10, validating ``repair_attempts <= 3``), ``param_edits``
    scored separately with ``llm_calls == 0``; explicit gate booleans and
    explicit ``is_dry_run`` / ``is_real_llm_benchmark`` truth markers. Mock or
    dry-run results can never be labelled as a real LLM benchmark.
  * ``--dry-run`` CLI producing a ``readiness_report`` JSON with hashes,
    counts and schema/prompt version references only and ``real_llm_calls: 0``.

This module NEVER calls an LLM, never touches the network, never modifies a
file (only ``--out`` writes a new report) and never fabricates a benchmark
score. Public and held-out suites are separate tables.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.llm.prompts import PROMPT_VERSION, prompt_hashes  # noqa: E402

PUBLIC_PARTS_DIR = REPO_ROOT / "tests" / "parts"
MANIFEST_SCHEMA = "ais-readiness-manifest-v1"
REPORT_SCHEMA = "ais-readiness-report-v1"
TWO_RATES_SCHEMA = "ais-two-rates-v1"
PART_SPEC_SCHEMA_VERSION = "1.0"

EXPECTED_PARTS_DEFAULT = 10
QUALIFY_FIRST_PASS = 8  # first-pass >= 8/10
QUALIFY_POST_REPAIR = 9  # post-repair (<=3 repairs) >= 9/10
MAX_REPAIR_ATTEMPTS = 3

# Shared, non-part files in the suite layout (tests/parts/README.md and
# tests/heldout/README.md): relpath -> stable manifest id.
SHARED_FILES: dict[str, str] = {
    "prompts.json": "prompts",
    "param_edits.json": "param_edits",
}


class ReadinessError(RuntimeError):
    """Structured error (code-only message; never echoes private content)."""

    def __init__(self, message: str, code: str = "READINESS_ERROR"):
        super().__init__(message)
        self.code = code


class HeldoutLeakError(ReadinessError):
    """Raised when a held-out secret snippet is found in a report/manifest."""

    def __init__(self, message: str, code: str = "HELDOUT_LEAK_DETECTED"):
        super().__init__(message, code=code)


# ---------------------------------------------------------------------------
# Hashing / file discovery
# ---------------------------------------------------------------------------


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    """Stream-hash a file's raw bytes (never decodes text)."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _iter_candidate_files(root: Path) -> list[Path]:
    """Deterministically list evaluation-relevant files under ``root``.

    Includes root ``*.json`` files and everything under ``scripts/``; ignores
    documentation (``*.md``), hidden files/dirs and Python bytecode caches.
    """
    files: list[Path] = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        if any(part == "__pycache__" or part.startswith(".") for part in rel_parts):
            continue
        if p.suffix in (".pyc", ".pyo"):
            continue
        if len(rel_parts) == 1 and p.suffix.lower() == ".md":
            continue
        files.append(p)
    files.sort(key=lambda p: p.relative_to(root).as_posix())
    return files


def _hash_candidate_files(root: Path) -> dict[str, dict[str, Any]]:
    """Map relpath -> {sha256, bytes} for candidate files (bytes only)."""
    out: dict[str, dict[str, Any]] = {}
    for p in _iter_candidate_files(root):
        rel = p.relative_to(root).as_posix()
        out[rel] = {"sha256": _sha256_file(p), "bytes": p.stat().st_size}
    return out


def _manifest_root_sha256(entries: Sequence[Mapping[str, Any]]) -> str:
    """Deterministic aggregate hash over the manifest's (sha256, relpath) lines."""
    lines = [f"{e['sha256']}  {e['relpath']}" for e in entries]
    return _sha256_bytes("\n".join(lines).encode("utf-8"))


def _build_manifest(
    suite_dir: str | Path,
    *,
    suite: str,
    expected_parts: int = EXPECTED_PARTS_DEFAULT,
) -> dict[str, Any]:
    """Build a deterministic manifest by hashing bytes only.

    Zero-leak invariant: this function never opens any file in text mode and
    never parses JSON; it only lists filenames, stats sizes and hashes bytes.
    """
    root = Path(suite_dir)
    if not root.is_dir():
        raise ReadinessError(f"suite directory does not exist: {root}", code="DIR_NOT_FOUND")

    entries: list[dict[str, Any]] = []
    spec_ids: list[str] = []
    script_ids: list[str] = []

    for p in _iter_candidate_files(root):
        rel = p.relative_to(root).as_posix()
        parts = rel.split("/")
        if rel in SHARED_FILES:
            entry_id = SHARED_FILES[rel]
        elif len(parts) == 1 and p.suffix == ".json":
            entry_id = p.stem
            spec_ids.append(entry_id)
        elif len(parts) == 2 and parts[0] == "scripts" and p.suffix == ".py":
            entry_id = p.stem
            script_ids.append(entry_id)
        else:
            raise ReadinessError(
                f"unexpected file in {suite} suite directory: {rel}",
                code="UNEXPECTED_FILE",
            )
        entries.append(
            {
                "id": entry_id,
                "relpath": rel,
                "sha256": _sha256_file(p),
                "bytes": p.stat().st_size,
            }
        )

    spec_set, script_set = set(spec_ids), set(script_ids)
    missing_scripts = sorted(spec_set - script_set)
    orphan_scripts = sorted(script_set - spec_set)
    if missing_scripts:
        raise ReadinessError(
            f"missing reference script for parts: {', '.join(missing_scripts)}",
            code="PART_SCRIPT_MISSING",
        )
    if orphan_scripts:
        raise ReadinessError(
            f"reference script without matching spec: {', '.join(orphan_scripts)}",
            code="ORPHAN_SCRIPT",
        )
    if len(spec_set) != expected_parts:
        raise ReadinessError(
            f"expected exactly {expected_parts} parts in {suite} suite, found {len(spec_set)}",
            code="PART_COUNT_MISMATCH",
        )

    entries.sort(key=lambda e: e["relpath"])
    return {
        "schema": MANIFEST_SCHEMA,
        "suite": suite,
        "part_count": len(spec_set),
        "file_count": len(entries),
        "parts": sorted(spec_set),
        "root_sha256": _manifest_root_sha256(entries),
        "entries": entries,
    }


def _ensure_outside_repo(heldout_dir: str | Path, repo_root: str | Path = REPO_ROOT) -> Path:
    resolved = Path(heldout_dir).expanduser().resolve()
    root = Path(repo_root).resolve()
    if resolved == root or root in resolved.parents:
        raise ReadinessError(
            "held-out directory must live outside the repository (private location)",
            code="HELDOUT_DIR_NOT_PRIVATE",
        )
    if not resolved.is_dir():
        raise ReadinessError(f"held-out directory does not exist: {resolved}", code="HELDOUT_DIR_NOT_FOUND")
    return resolved


# ---------------------------------------------------------------------------
# Public / held-out manifests
# ---------------------------------------------------------------------------


def build_public_manifest(
    public_dir: str | Path,
    *,
    expected_parts: int = EXPECTED_PARTS_DEFAULT,
) -> dict[str, Any]:
    """Scan the public 10-part set and return a deterministic SHA-256 manifest.

    Each entry carries only ``id``, ``relpath``, ``sha256`` and ``bytes``.
    Raises ``PART_COUNT_MISMATCH`` unless exactly ``expected_parts`` (10) parts
    (``<ID>.json`` + ``scripts/<ID>.py`` pairs) are found.
    """
    return _build_manifest(public_dir, suite="public", expected_parts=expected_parts)


def build_heldout_manifest(
    heldout_dir: str | Path,
    *,
    expected_parts: int = EXPECTED_PARTS_DEFAULT,
    repo_root: str | Path = REPO_ROOT,
) -> dict[str, Any]:
    """Build a STRICT ZERO-LEAK manifest for a private held-out directory.

    The directory must live outside the repository. Only raw bytes are read to
    compute ``sha256`` / ``bytes`` / counts; files are never decoded or parsed,
    and no prompt text, title, summary, parameter value or content field name
    can appear in the returned (or serialized) structure — only structural ids,
    relpaths, SHA-256 digests, byte sizes and counts.
    """
    private_dir = _ensure_outside_repo(heldout_dir, repo_root)
    return _build_manifest(private_dir, suite="heldout", expected_parts=expected_parts)


def assert_no_heldout_leak(
    report_dict: Any,
    secret_snippets: Iterable[str] | str,
) -> bool:
    """Detect held-out content leaks in a manifest/report structure.

    Serializes ``report_dict`` (or accepts a string) and scans for every
    non-empty snippet (raw and JSON-escaped form). Returns ``True`` when clean;
    raises ``HeldoutLeakError`` otherwise. The error message deliberately
    contains only snippet indices / digest prefixes — never the snippet text.
    """
    if isinstance(secret_snippets, str):
        secret_snippets = [secret_snippets]
    snippets = [s for s in secret_snippets if isinstance(s, str) and s]
    if isinstance(report_dict, str):
        blob = report_dict
    else:
        try:
            blob = json.dumps(report_dict, ensure_ascii=False, sort_keys=True, default=str)
        except Exception:  # noqa: BLE001 - fall back to plain text scan
            blob = str(report_dict)

    matched_indices: list[int] = []
    for idx, snippet in enumerate(snippets):
        escaped = json.dumps(snippet, ensure_ascii=False)[1:-1]
        if snippet in blob or (escaped and escaped != snippet and escaped in blob):
            matched_indices.append(idx)
    if matched_indices:
        hashes = [f"{_sha256_bytes(snippets[i].encode('utf-8'))[:12]}…" for i in matched_indices]
        raise HeldoutLeakError(
            "held-out leak detected: "
            f"{len(matched_indices)} secret snippet(s) matched at index {matched_indices} "
            f"(snippet sha256 prefixes: {', '.join(hashes)})",
            code="HELDOUT_LEAK_DETECTED",
        )
    return True


# ---------------------------------------------------------------------------
# Integrity verification
# ---------------------------------------------------------------------------


def _expected_entry_map(expected_manifest: Any) -> dict[str, dict[str, Any]]:
    if isinstance(expected_manifest, Mapping):
        entries = expected_manifest.get("entries")
    elif isinstance(expected_manifest, (list, tuple)):
        entries = list(expected_manifest)
    else:
        raise ReadinessError("expected_manifest must be a manifest dict or entry list", code="INVALID_MANIFEST")
    if not isinstance(entries, (list, tuple)):
        raise ReadinessError("manifest has no 'entries' list", code="INVALID_MANIFEST")
    out: dict[str, dict[str, Any]] = {}
    for e in entries:
        if not isinstance(e, Mapping) or "relpath" not in e or "sha256" not in e:
            raise ReadinessError("manifest entry requires 'relpath' and 'sha256'", code="INVALID_MANIFEST")
        rel = str(e["relpath"])
        rp = Path(rel)
        if not rel or rp.is_absolute() or ".." in rp.parts:
            raise ReadinessError(f"invalid manifest relpath: {rel!r}", code="INVALID_MANIFEST")
        key = rp.as_posix()
        if key in out:
            raise ReadinessError(f"duplicate manifest entry: {key}", code="INVALID_MANIFEST")
        out[key] = {"sha256": str(e["sha256"]), "bytes": e.get("bytes")}
    return out


def verify_manifest_integrity(dir_path: str | Path, expected_manifest: Any) -> dict[str, Any]:
    """Compare a directory against a manifest (counts, add/remove, SHA-256).

    Returns a structured verdict::

        {
          "ok": bool,
          "missing": [relpath, ...],           # in manifest, absent on disk
          "extra": [relpath, ...],             # on disk, not in manifest
          "mismatched": [{relpath, expected_sha256, actual_sha256,
                          expected_bytes, actual_bytes}, ...],
          "expected_count": int,
          "actual_count": int,
          "matched_count": int,
        }

    Only file bytes are hashed; nothing is decoded (safe for held-out dirs).
    """
    root = Path(dir_path)
    if not root.is_dir():
        raise ReadinessError(f"directory does not exist: {root}", code="DIR_NOT_FOUND")
    expected = _expected_entry_map(expected_manifest)
    actual = _hash_candidate_files(root)

    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    mismatched: list[dict[str, Any]] = []
    matched = 0
    for rel in sorted(set(expected) & set(actual)):
        exp, act = expected[rel], actual[rel]
        sha_ok = exp["sha256"].lower() == str(act["sha256"]).lower()
        bytes_ok = exp.get("bytes") is None or exp.get("bytes") == act["bytes"]
        if sha_ok and bytes_ok:
            matched += 1
        else:
            mismatched.append(
                {
                    "relpath": rel,
                    "expected_sha256": exp["sha256"],
                    "actual_sha256": act["sha256"],
                    "expected_bytes": exp.get("bytes"),
                    "actual_bytes": act["bytes"],
                }
            )
    return {
        "ok": not missing and not extra and not mismatched,
        "missing": missing,
        "extra": extra,
        "mismatched": mismatched,
        "expected_count": len(expected),
        "actual_count": len(actual),
        "matched_count": matched,
    }


# ---------------------------------------------------------------------------
# Two-rate raw-count summary (public / held-out separate, param edits separate)
# ---------------------------------------------------------------------------


def _normalize_suite_name(name: Any) -> str | None:
    if name is None:
        return None
    key = str(name).strip().lower().replace("-", "").replace("_", "")
    if key == "public":
        return "public"
    if key in ("heldout", "private"):
        return "heldout"
    raise ReadinessError(f"unknown suite name: {name!r} (expected 'public' or 'heldout')", code="INVALID_SUITE")


def _as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y")
    return bool(value)


def _summarize_param_edits(param_edits: Any) -> dict[str, Any]:
    """Summarize the deterministic 0-LLM param-edit suite separately."""
    base: dict[str, Any] = {
        "suite": "param_edits",
        "deterministic": True,
        "uses_llm": False,
        "total": 0,
        "passed": 0,
        "raw": "not_available",
        "llm_calls": 0,
        "llm_calls_zero": True,
        "reported_passed": 0,
        "counted_separately": True,
        "included_in_llm_rates": False,
    }
    if param_edits is None:
        return base

    groups: list[Any] | None = None
    if isinstance(param_edits, Mapping):
        raw_groups = param_edits.get("groups")
        if isinstance(raw_groups, list):
            groups = raw_groups
        total = int(param_edits.get("total") or 0)
        reported_passed = int(param_edits.get("passed") or 0)
        llm_calls = int(param_edits.get("llm_calls") or 0)
        if total == 0 and reported_passed:
            total = reported_passed
    elif isinstance(param_edits, (list, tuple)):
        groups = list(param_edits)
        total = 0
        reported_passed = 0
        llm_calls = 0
    else:
        raise ReadinessError("param_edits must be a mapping or list", code="INVALID_RESULTS_SHAPE")

    if groups is not None:
        total = len(groups)
        llm_calls = 0
        reported_passed = 0
        zero_llm_passed = 0
        for g in groups:
            if not isinstance(g, Mapping):
                continue
            calls = int(g.get("llm_calls") or 0)
            llm_calls += calls
            if bool(g.get("passed")):
                reported_passed += 1
                if calls == 0:
                    zero_llm_passed += 1
        passed = zero_llm_passed
    else:
        # A summary-only dict cannot prove per-group calls; only accept its
        # passed count as 0-LLM when the aggregate llm_calls is exactly 0.
        passed = reported_passed if llm_calls == 0 else 0

    base.update(
        {
            "total": total,
            "passed": passed,
            "raw": f"{passed}/{total}",
            "llm_calls": llm_calls,
            "llm_calls_zero": llm_calls == 0,
            "reported_passed": reported_passed,
        }
    )
    return base


def _summarize_single_suite(
    data: Any,
    *,
    suite: str | None = None,
    expected_total: int | None = EXPECTED_PARTS_DEFAULT,
    is_dry_run: bool | None = None,
    is_real_llm_benchmark: bool | None = None,
) -> dict[str, Any]:
    """Summarize one suite (public or heldout) from a runner report or records."""
    records: list[Any]
    param_edits_input: Any = None
    runner_style = False
    provider: Any = None
    dry_flag = False
    skipped = False
    claimed_real: bool | None = None
    status: Any = None
    raw_input: Mapping[str, Any] | None = None

    if isinstance(data, Mapping):
        raw_input = data
        suite = suite if suite is not None else _normalize_suite_name(data.get("suite"))
        status = data.get("status")
        is_runner = ("part_records" in data) or ("llm_suite" in data)
        if is_runner:
            runner_style = True
            records = list(data.get("part_records") or [])
            llm_suite = data.get("llm_suite") if isinstance(data.get("llm_suite"), Mapping) else {}
            if bool(llm_suite.get("skipped")):
                skipped = True
            if bool(data.get("skip_llm")):
                skipped = True
            meta = data.get("metadata") if isinstance(data.get("metadata"), Mapping) else {}
            provider = meta.get("provider") if meta.get("provider") is not None else data.get("provider")
            dry_flag = bool(data.get("dry_run") or data.get("is_dry_run") or status == "dry_run")
            if data.get("executed") is False:
                dry_flag = True
            param_edits_input = data.get("param_edits")
            groups = data.get("param_edit_groups")
            if isinstance(param_edits_input, Mapping) and isinstance(groups, list) and groups:
                param_edits_input = dict(param_edits_input)
                param_edits_input["groups"] = groups
            if "is_real_llm_benchmark" in data:
                claimed_real = _as_bool(data.get("is_real_llm_benchmark"))
        else:
            records = list(data.get("records") or [])
            param_edits_input = data.get("param_edits")
            provider = data.get("provider")
            if provider is None and isinstance(data.get("metadata"), Mapping):
                provider = data["metadata"].get("provider")
            dry_flag = bool(data.get("dry_run") or data.get("is_dry_run") or status == "dry_run")
            skipped = bool(data.get("skip_llm") or data.get("skipped"))
            if "is_real_llm_benchmark" in data:
                claimed_real = _as_bool(data.get("is_real_llm_benchmark"))
    elif isinstance(data, (list, tuple)):
        records = list(data)
    else:
        raise ReadinessError("results must be a report dict, records dict or records list", code="INVALID_RESULTS_SHAPE")

    suite = _normalize_suite_name(suite) if suite is not None else None
    if is_dry_run is not None:
        dry_flag = bool(is_dry_run)
    if claimed_real is None and is_real_llm_benchmark is not None:
        claimed_real = bool(is_real_llm_benchmark)

    mock_provider = str(provider or "").strip().lower() == "mock"

    if claimed_real is True and (dry_flag or mock_provider or skipped):
        reasons = []
        if dry_flag:
            reasons.append("dry_run")
        if mock_provider:
            reasons.append("mock provider")
        if skipped:
            reasons.append("skipped")
        raise ReadinessError(
            "refusing to mark mock/dry-run/skipped results as is_real_llm_benchmark=True: "
            + ", ".join(reasons),
            code="FAKE_REAL_BENCHMARK_REFUSED",
        )

    param_edits_summary = _summarize_param_edits(param_edits_input)

    if not records:
        if dry_flag or skipped:
            not_run = "not_run (dry-run)" if dry_flag else "not_run (skipped)"
            return {
                "schema": TWO_RATES_SCHEMA,
                "suite": suite,
                "is_dry_run": bool(dry_flag),
                "is_real_llm_benchmark": False,
                "mock_provider": mock_provider,
                "real_llm_calls": 0,
                "total_parts": 0,
                "first_pass": "not_run",
                "first_pass_count": 0,
                "first_pass_raw": not_run,
                "post_repair": "not_run",
                "post_repair_count": 0,
                "post_repair_raw": not_run,
                "meets_first_pass_gate": False,
                "meets_post_repair_gate": False,
                "gate_thresholds": {
                    "first_pass_min": QUALIFY_FIRST_PASS,
                    "post_repair_min": QUALIFY_POST_REPAIR,
                    "max_repair_attempts": MAX_REPAIR_ATTEMPTS,
                },
                "param_edits": param_edits_summary,
                "llm_rates_include_param_edits": False,
                "note": "Dry-run/skipped: no LLM records executed; no rates computed and no score fabricated.",
            }
        raise ReadinessError("no part records supplied", code="NO_RECORDS")

    first_count = 0
    post_count = 0
    llm_calls_total = 0
    max_repair = 0
    for i, rec in enumerate(records):
        if not isinstance(rec, Mapping):
            raise ReadinessError(f"record #{i + 1} is not an object", code="INVALID_RECORD")
        pid = str(rec.get("part") or rec.get("id") or f"#{i + 1}")
        raw_attempts = rec.get("repair_attempts", rec.get("repair_rounds", 0))
        if isinstance(raw_attempts, bool) or not isinstance(raw_attempts, int) or raw_attempts < 0:
            raise ReadinessError(
                f"part {pid}: repair_attempts must be a non-negative integer",
                code="INVALID_RECORD",
            )
        if raw_attempts > MAX_REPAIR_ATTEMPTS:
            raise ReadinessError(
                f"part {pid}: repair_attempts={raw_attempts} exceeds max {MAX_REPAIR_ATTEMPTS}",
                code="REPAIR_ATTEMPTS_EXCEEDED",
            )
        passed = _as_bool(rec.get("passed"))
        fp = _as_bool(rec.get("first_pass"))
        if fp is None:
            fp = bool(passed) and raw_attempts == 0
        pr = _as_bool(rec.get("post_repair"))
        if pr is None:
            pr = bool(passed) and raw_attempts <= MAX_REPAIR_ATTEMPTS
        if fp and raw_attempts != 0:
            raise ReadinessError(
                f"part {pid}: first_pass=True requires 0 repair attempts (got {raw_attempts})",
                code="INCONSISTENT_FIRST_PASS",
            )
        if fp and not pr:
            raise ReadinessError(
                f"part {pid}: first_pass=True must also be post_repair=True",
                code="INCONSISTENT_RATE_RECORD",
            )
        calls = rec.get("llm_calls", 0)
        calls = 0 if calls is None else calls
        if isinstance(calls, bool) or not isinstance(calls, int) or calls < 0:
            raise ReadinessError(f"part {pid}: llm_calls must be a non-negative integer", code="INVALID_RECORD")
        first_count += int(bool(fp))
        post_count += int(bool(pr))
        llm_calls_total += calls
        max_repair = max(max_repair, raw_attempts)

    total = len(records)
    if expected_total is not None and total != expected_total:
        raise ReadinessError(
            f"expected exactly {expected_total} part records, got {total}",
            code="PART_COUNT_MISMATCH",
        )

    if claimed_real is True:
        is_real = True
    elif claimed_real is False:
        is_real = False
    else:
        # Derive truth only from a full runner report with positive evidence.
        evidence = (
            runner_style
            and raw_input is not None
            and raw_input.get("status") == "ok"
            and not dry_flag
            and not skipped
            and not mock_provider
            and bool(provider)
            and llm_calls_total > 0
        )
        is_real = bool(evidence)

    first_raw = f"{first_count}/{total}"
    post_raw = f"{post_count}/{total}"
    return {
        "schema": TWO_RATES_SCHEMA,
        "suite": suite,
        "is_dry_run": bool(dry_flag),
        "is_real_llm_benchmark": bool(is_real),
        "mock_provider": mock_provider,
        "real_llm_calls": llm_calls_total,
        "total_parts": total,
        "first_pass": first_raw,
        "first_pass_count": first_count,
        "first_pass_raw": first_raw,
        "post_repair": post_raw,
        "post_repair_count": post_count,
        "post_repair_raw": post_raw,
        "meets_first_pass_gate": first_count >= QUALIFY_FIRST_PASS,
        "meets_post_repair_gate": post_count >= QUALIFY_POST_REPAIR,
        "max_repair_attempts_observed": max_repair,
        "gate_thresholds": {
            "first_pass_min": QUALIFY_FIRST_PASS,
            "post_repair_min": QUALIFY_POST_REPAIR,
            "max_repair_attempts": MAX_REPAIR_ATTEMPTS,
        },
        "param_edits": param_edits_summary,
        "llm_rates_include_param_edits": False,
        "note": (
            "Raw counts only. Public and held-out suites are reported separately and never "
            "mixed. Param-edit pass counts are deterministic 0-LLM and excluded from LLM rates."
        ),
    }


def summarize_two_rates(
    results: Any,
    *,
    suite: str | None = None,
    expected_total: int | None = EXPECTED_PARTS_DEFAULT,
    is_dry_run: bool | None = None,
    is_real_llm_benchmark: bool | None = None,
) -> dict[str, Any]:
    """Summarize first-pass / post-repair raw counts (+ separate param edits).

    Accepts:
      * a single-suite runner report (``part_records`` / ``llm_suite`` /
        ``param_edits`` shape, as written by ``eval/run_benchmark.py``),
      * a single-suite mapping ``{"suite": ..., "records": [...], "param_edits": ...}``
        (or a plain list of records),
      * a multi-suite mapping ``{"public": <suite input>, "heldout": <suite input>}``
        — each suite is summarized independently and NEVER combined.

    Rules enforced:
      * every record must have ``repair_attempts`` (alias ``repair_rounds``) <= 3;
      * ``first_pass`` implies 0 repairs and ``post_repair=True``;
      * ``meets_first_pass_gate = first >= 8`` and
        ``meets_post_repair_gate = post >= 9`` (raw counts always included);
      * param edits are counted separately and only when ``llm_calls == 0``;
      * mock / dry-run / skipped results can never be labelled as a real LLM
        benchmark (``is_real_llm_benchmark=True`` is refused).
    """
    if isinstance(results, Mapping) and suite is None and not any(
        k in results for k in ("records", "part_records", "llm_suite", "dry_run", "is_dry_run", "status", "suite")
    ):
        suite_inputs: dict[str, Any] = {}
        for key, value in results.items():
            name = _normalize_suite_name(key) if str(key).strip().lower().replace("-", "").replace("_", "") in (
                "public",
                "heldout",
                "private",
            ) else None
            if name is not None:
                suite_inputs[name] = value
        if suite_inputs:
            summaries: dict[str, Any] = {}
            for name in ("public", "heldout"):
                if name in suite_inputs:
                    summaries[name] = _summarize_single_suite(
                        suite_inputs[name],
                        suite=name,
                        expected_total=expected_total,
                        is_dry_run=is_dry_run,
                        is_real_llm_benchmark=is_real_llm_benchmark,
                    )
            return {
                "schema": TWO_RATES_SCHEMA,
                "suites": summaries,
                "suites_reported_separately": True,
                "mixed": False,
                "is_dry_run": all(s["is_dry_run"] for s in summaries.values()),
                "is_real_llm_benchmark": bool(summaries) and all(
                    s["is_real_llm_benchmark"] for s in summaries.values()
                ),
                "real_llm_calls": sum(s["real_llm_calls"] for s in summaries.values()),
                "note": "Public and held-out suites are reported separately and never combined into one rate.",
            }

    return _summarize_single_suite(
        results,
        suite=suite,
        expected_total=expected_total,
        is_dry_run=is_dry_run,
        is_real_llm_benchmark=is_real_llm_benchmark,
    )


# ---------------------------------------------------------------------------
# Offline dry-run readiness report
# ---------------------------------------------------------------------------


def _read_public_prompt_version(public_dir: str | Path) -> str | None:
    """Read the public suite prompt_version (public files only, never held-out)."""
    try:
        doc = json.loads((Path(public_dir) / "prompts.json").read_text(encoding="utf-8"))
        version = doc.get("prompt_version")
        return str(version) if version is not None else None
    except Exception:  # noqa: BLE001 - optional metadata only
        return None


def build_readiness_report(
    public_dir: str | Path = PUBLIC_PARTS_DIR,
    heldout_dir: str | Path | None = None,
    *,
    repo_root: str | Path = REPO_ROOT,
    expected_parts: int = EXPECTED_PARTS_DEFAULT,
) -> dict[str, Any]:
    """Build the offline ``readiness_report`` JSON (zero LLM calls, no scores).

    Contains only SHA-256 hashes, counts and schema/prompt version references.
    Explicitly marks ``real_llm_calls: 0``, ``is_dry_run: True`` and
    ``is_real_llm_benchmark: False``. For a private held-out dir only the
    zero-leak manifest (ids / relpaths / hashes / bytes / counts) is included.
    """
    public_manifest = build_public_manifest(public_dir, expected_parts=expected_parts)
    heldout_manifest: dict[str, Any] | None = None
    if heldout_dir is not None:
        heldout_manifest = build_heldout_manifest(
            heldout_dir,
            expected_parts=expected_parts,
            repo_root=repo_root,
        )

    counts = {
        "public_parts": public_manifest["part_count"],
        "public_files": public_manifest["file_count"],
        "heldout_parts": heldout_manifest["part_count"] if heldout_manifest else 0,
        "heldout_files": heldout_manifest["file_count"] if heldout_manifest else 0,
    }
    if heldout_manifest is not None:
        heldout_section: dict[str, Any] = {"configured": True, **heldout_manifest}
    else:
        heldout_section = {
            "configured": False,
            "schema": MANIFEST_SCHEMA,
            "suite": "heldout",
            "part_count": 0,
            "file_count": 0,
            "parts": [],
            "root_sha256": None,
            "entries": [],
        }

    return {
        "report_type": "readiness_report",
        "schema": REPORT_SCHEMA,
        "mode": "dry_run",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dry_run": True,
        "is_dry_run": True,
        "is_real_llm_benchmark": False,
        "llm_benchmark_executed": False,
        "real_llm_calls": 0,
        "part_spec_schema_version": PART_SPEC_SCHEMA_VERSION,
        "prompt_template_version": PROMPT_VERSION,
        "prompt_template_hashes": prompt_hashes(),
        "public_prompt_version": _read_public_prompt_version(public_dir),
        "scoring_rules": {
            "first_pass_min": f"{QUALIFY_FIRST_PASS}/{EXPECTED_PARTS_DEFAULT}",
            "post_repair_min": f"{QUALIFY_POST_REPAIR}/{EXPECTED_PARTS_DEFAULT}",
            "max_repair_attempts": MAX_REPAIR_ATTEMPTS,
            "param_edits_llm_calls": 0,
            "raw_counts_only": True,
            "suites_reported_separately": True,
        },
        "counts": counts,
        "public": {"configured": True, **public_manifest},
        "heldout": heldout_section,
        "note": (
            "Offline readiness dry-run only: SHA-256 hashes, counts and version references. "
            "No LLM was called (real_llm_calls=0); no benchmark score is produced or fabricated."
        ),
    }


# Backwards/clear alias for the CLI --dry-run report name.
build_dry_run_report = build_readiness_report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="W5 offline eval-readiness runway (manifests, integrity, two-rate summary, --dry-run REPORT)"
    )
    ap.add_argument("--dry-run", action="store_true", help="build offline readiness_report JSON (hashes/counts/versions only; real_llm_calls=0)")
    ap.add_argument("--public-dir", default=str(PUBLIC_PARTS_DIR), help="public 10-part suite directory")
    ap.add_argument("--heldout-dir", default=None, help="external PRIVATE held-out directory (must be outside the repo)")
    ap.add_argument("--expected-parts", type=int, default=EXPECTED_PARTS_DEFAULT)
    ap.add_argument("--summarize", default=None, metavar="REPORT_JSON", help="offline replay: summarize two rates from a runner report JSON (read-only)")
    ap.add_argument("--out", default=None, help="write the JSON report to this path")
    ap.add_argument("--json", action="store_true", help="print full JSON to stdout")
    return ap


def _emit(payload: Mapping[str, Any], args: argparse.Namespace) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
    if args.json:
        print(text)
        return
    if payload.get("report_type") == "readiness_report":
        counts = payload.get("counts") or {}
        print(
            f"readiness=dry_run real_llm_calls={payload.get('real_llm_calls')} "
            f"public_parts={counts.get('public_parts')} public_files={counts.get('public_files')} "
            f"heldout_parts={counts.get('heldout_parts')} heldout_files={counts.get('heldout_files')} "
            f"prompt_template={payload.get('prompt_template_version')} "
            f"public_root_sha256={(payload.get('public') or {}).get('root_sha256')}"
        )
    elif payload.get("report_type") == "two_rates_summary":
        suites = payload.get("suites") or {payload.get("suite") or "suite": payload}
        for name, s in suites.items():
            print(
                f"suite={name} first_pass={s.get('first_pass')} post_repair={s.get('post_repair')} "
                f"meets_first_pass_gate={s.get('meets_first_pass_gate')} "
                f"meets_post_repair_gate={s.get('meets_post_repair_gate')} "
                f"param_edits={(s.get('param_edits') or {}).get('raw')} "
                f"is_real_llm_benchmark={s.get('is_real_llm_benchmark')}"
            )
    print(f"out={args.out or '(stdout summary only)'}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.dry_run and not args.summarize:
        build_parser().print_help()
        return 2
    try:
        if args.summarize:
            report = json.loads(Path(args.summarize).read_text(encoding="utf-8"))
            summary = summarize_two_rates(report, expected_total=args.expected_parts)
            payload: dict[str, Any] = {"report_type": "two_rates_summary", **summary}
            _emit(payload, args)
            return 0
        readiness_report = build_readiness_report(
            args.public_dir,
            args.heldout_dir,
            expected_parts=args.expected_parts,
        )
        if not args.json and not args.out:
            _emit(readiness_report, args)
            return 0
        _emit(readiness_report, args)
        return 0
    except ReadinessError as exc:
        error_payload = {"status": "error", "error": {"code": exc.code, "message": str(exc)}}
        if args.json:
            print(json.dumps(error_payload, ensure_ascii=False, indent=2))
        else:
            print(f"error {exc.code}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
