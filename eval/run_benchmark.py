#!/usr/bin/env python3
"""Phase 1 M5 benchmark runner SKELETON — public / held-out suites (real LLM only).

NO private held-out prompt, PartSpec, answer or numbering detail lives in this
repository. For ``--suite heldout`` the runner reads ONLY from an external
private directory (``--heldout-dir``, refused if it lies inside the repository)
after verifying every file against the public SHA-256 manifest
(``tests/heldout/manifest.sha256`` or ``--manifest``).

What this runner implements (docs/ROADMAP.md §3 / §3.5 / §3.6):
  * ``--suite public``  : prompts from ``tests/parts/prompts.json`` (public).
  * ``--suite heldout`` : prompts/specs/scripts read from the private dir only,
                          SHA-256 verified, never printed in summaries.
  * Fixed model / temperature=0.0 / prompt version + prompt SHA-256 hashes are
    recorded in every report; ``mock`` provider is REFUSED for scoring; each
    part runs EXACTLY ONE round (no best-of-N cherry picking).
  * First-pass rate and post-repair rate (<=3 repairs) are reported separately
    as RAW COUNTS (e.g. ``8/10``), never only as percentages.
  * Parameter-edit pass rate is deterministic, 0 LLM calls, scored separately
    (raw counts e.g. ``20/20 passed``).
  * Dry-run / ``--skip-llm`` never call an LLM and never fabricate scores.

This is the M5-prep SKELETON: no real-LLM benchmark score is produced by the
repo's test suite. A real run needs a configured LLM (cloud Key or local
Ollama / OpenAI-compatible server) and, for held-out, a reviewer-populated
manifest + private directory.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.config import load_settings  # noqa: E402
from ais.llm.client import LLMConfig, LLMConfigError  # noqa: E402
from ais.llm.prompts import PROMPT_VERSION, prompt_hashes  # noqa: E402
from eval.param_edits import run_param_edit_suite  # noqa: E402

PUBLIC_PARTS_DIR = REPO_ROOT / "tests" / "parts"
DEFAULT_HELDOUT_MANIFEST = REPO_ROOT / "tests" / "heldout" / "manifest.sha256"
MANIFEST_HEADER = "# ais-heldout-manifest-v1"
QUALIFY_FIRST_PASS = (8, 10)  # docs/ROADMAP.md §3: first-pass >= 8/10
QUALIFY_POST_REPAIR = (9, 10)  # post-repair <= 3 >= 9/10
MAX_CLARIFY_ROUNDS = 3
MAX_REPAIR_ROUNDS = 3

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class BenchmarkError(RuntimeError):
    def __init__(self, message: str, code: str = "BENCHMARK_ERROR", exit_code: int = 2):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


class ManifestError(BenchmarkError):
    def __init__(self, message: str, code: str = "HELDOUT_MANIFEST_ERROR"):
        super().__init__(message, code=code, exit_code=2)


class BenchmarkConfigError(BenchmarkError):
    def __init__(self, message: str, code: str = "LLM_CONFIG_ERROR"):
        super().__init__(message, code=code, exit_code=3)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def raw_count(passed: int, total: int) -> str:
    """Raw-count string (never percentage-only)."""
    return f"{passed}/{total}"


def parse_manifest(path: Path) -> list[tuple[str, str]]:
    """Parse ``<sha256>  <relative-path>`` lines (comments/blanks ignored)."""
    if not path.exists():
        raise ManifestError(f"held-out manifest not found: {path}")
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise ManifestError(f"malformed manifest line {lineno}: expected '<sha256>  <relpath>'")
        digest, rel = parts[0].lower(), parts[1].strip()
        if rel.startswith("*"):  # sha256sum binary-mode marker
            rel = rel[1:]
        if not _SHA_RE.match(digest):
            raise ManifestError(f"manifest line {lineno}: not a 64-hex sha256 digest")
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts or not rel:
            raise ManifestError(f"manifest line {lineno}: relative path escapes private dir: {rel!r}")
        key = rel_path.as_posix()
        if key in seen:
            raise ManifestError(f"manifest line {lineno}: duplicate entry for {key}")
        seen.add(key)
        entries.append((digest, key))
    if not entries:
        raise ManifestError(
            "held-out manifest has no entries (the held-out set has not been prepared yet; "
            "the reviewer must populate the private files and their SHA-256 digests first)",
            code="HELDOUT_MANIFEST_EMPTY",
        )
    return entries


def ensure_private_dir(heldout_dir: Path, repo_root: Path = REPO_ROOT) -> Path:
    """The held-out dir must exist and must live OUTSIDE the repository."""
    resolved = heldout_dir.expanduser().resolve()
    root = repo_root.resolve()
    if resolved == root or root in resolved.parents:
        raise BenchmarkError(
            f"held-out directory must be outside the repository (private location), got {resolved}",
            code="HELDOUT_DIR_NOT_PRIVATE",
        )
    if not resolved.is_dir():
        raise BenchmarkError(f"held-out directory does not exist: {resolved}", code="HELDOUT_DIR_NOT_FOUND")
    return resolved


def verify_heldout_manifest(manifest_path: Path, heldout_dir: Path, *, repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    """Verify every manifest entry against files in the private held-out dir.

    Returns hashes + relative paths only — never file contents.
    """
    private_dir = ensure_private_dir(heldout_dir, repo_root)
    entries = parse_manifest(manifest_path)
    verified: list[dict[str, str]] = []
    for digest, rel in entries:
        target = (private_dir / rel).resolve()
        if private_dir not in target.parents and target != private_dir:
            raise ManifestError(f"manifest entry escapes private dir: {rel!r}", code="HELDOUT_MANIFEST_PATH_ESCAPE")
        if not target.is_file():
            raise ManifestError(f"manifest entry missing in private dir: {rel}", code="HELDOUT_FILE_MISSING")
        actual = sha256_file(target)
        if actual != digest:
            raise ManifestError(
                f"SHA-256 mismatch for {rel}: manifest {digest[:12]}… != actual {actual[:12]}…",
                code="HELDOUT_SHA256_MISMATCH",
            )
        verified.append({"path": rel, "sha256": digest})
    return {
        "manifest": str(manifest_path),
        "heldout_dir": str(private_dir),
        "entries_verified": len(verified),
        "files": verified,
    }


def load_prompt_doc(parts_dir: Path) -> dict[str, Any]:
    path = parts_dir / "prompts.json"
    if not path.exists():
        raise BenchmarkError(f"prompts.json not found in {parts_dir}", code="PROMPTS_MISSING")
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(doc.get("prompts"), dict) or not doc["prompts"]:
        raise BenchmarkError("prompts.json has no prompts", code="PROMPTS_EMPTY")
    return doc


def load_suite(suite: str, parts_dir: Path, verified_paths: set[str] | None = None) -> dict[str, Any]:
    """Load prompts + reference PartSpecs + scripts for a suite."""
    doc = load_prompt_doc(parts_dir)
    parts: dict[str, dict[str, Any]] = {}
    for part_id, prompt in doc["prompts"].items():
        spec_rel = f"{part_id}.json"
        script_rel = f"scripts/{part_id}.py"
        if verified_paths is not None and (spec_rel not in verified_paths or script_rel not in verified_paths):
            raise ManifestError(
                f"part {part_id} files are not covered by the verified manifest ({spec_rel}, {script_rel})",
                code="HELDOUT_UNVERIFIED_FILE",
            )
        spec_path = parts_dir / spec_rel
        script_path = parts_dir / script_rel
        if not spec_path.is_file() or not script_path.is_file():
            raise BenchmarkError(f"missing fixture files for {part_id} in {parts_dir}", code="PART_FIXTURE_MISSING")
        parts[part_id] = {
            "prompt": str(prompt),
            "spec": json.loads(spec_path.read_text(encoding="utf-8")),
            "script_path": str(script_path),
        }
    return {
        "prompt_version": str(doc.get("prompt_version") or PROMPT_VERSION),
        "prompt_sha256": {pid: sha256_text(str(p)) for pid, p in sorted(doc["prompts"].items())},
        "parts": parts,
        "parts_dir": str(parts_dir),
    }


def build_run_metadata(
    *,
    suite: str,
    config: LLMConfig,
    prompt_doc: dict[str, Any],
    parts_dir: Path,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fixed experiment record: model / temperature / prompt version + hashes."""
    meta: dict[str, Any] = {
        "benchmark": "ai-design-studio-phase1",
        "suite": suite,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "runner": "eval/run_benchmark.py",
        "model": config.model,
        "provider": config.provider,
        "mode": config.mode,
        "base_url": config.base_url,
        "temperature": config.temperature,
        "temperature_fixed_zero": abs(float(config.temperature)) <= 1e-9,
        "max_output_tokens": config.max_output_tokens,
        "api_key_configured": bool(config.key_configured),  # never the key itself
        "prompt_version": str(prompt_doc.get("prompt_version") or PROMPT_VERSION),
        "prompt_template_version": PROMPT_VERSION,
        "prompt_template_hashes": prompt_hashes(),
        "prompt_sha256": {pid: sha256_text(str(p)) for pid, p in sorted(prompt_doc["prompts"].items())},
        "parts_count": len(prompt_doc["prompts"]),
        "parts_dir_recorded": str(parts_dir) if suite == "public" else "<private-heldout-dir>",
        "rounds_per_part": 1,
        "max_repair_rounds": MAX_REPAIR_ROUNDS,
        "tolerance_mm": 0.01,
        "scoring_rules": {
            "first_pass": "passed hard gates C1-C5 with repair_rounds == 0 (clarifications do not break first-pass)",
            "post_repair": "passed hard gates C1-C5 within <=3 repair rounds (includes first-pass)",
            "param_edit": "deterministic 0-LLM recompute passes C1-C5 after PartSpec edits (scored separately)",
            "qualification": {"first_pass_min": "8/10", "post_repair_min": "9/10"},
        },
    }
    if extra:
        meta.update(extra)
    return meta


def check_llm_config(config: LLMConfig) -> None:
    """Refuse anything that could make the score non-comparable or fake."""
    if config.provider == "mock":
        raise BenchmarkConfigError(
            "mock provider is refused for benchmark scoring: a real LLM is required (docs/ROADMAP.md §3.5)",
            code="MOCK_PROVIDER_REFUSED",
        )
    if abs(float(config.temperature)) > 1e-9:
        raise BenchmarkConfigError(
            f"temperature must be fixed at 0.0, got {config.temperature} (anti-cherry-picking rule)",
            code="TEMPERATURE_NOT_FIXED",
        )
    if not config.model:
        raise BenchmarkConfigError("AIS_LLM_MODEL is not configured", code="LLM_CONFIG_ERROR")
    if config.mode == "cloud" and not config.key_configured:
        raise BenchmarkConfigError(
            "cloud mode requires AIS_LLM_API_KEY (no key configured); configure a cloud key or local brain",
            code="LLM_CONFIG_ERROR",
        )


def config_readiness(config: LLMConfig) -> dict[str, Any]:
    try:
        check_llm_config(config)
        return {"ready": True, "error_code": None, "error_message": None}
    except BenchmarkConfigError as exc:
        return {"ready": False, "error_code": exc.code, "error_message": str(exc)}


# ---- B2: normalized-token unique matching (Wave 1 track 3) -----------------
# Audit guardrails (Pachat #292):
#   * exact parameter-name match always wins and is never counted as a B2 hit;
#   * otherwise a reference parameter is accepted ONLY if (1) its normalized
#     token set shares >= 2 tokens with the asked parameter name, (2) the
#     question's suggested_value is strictly equal (numeric tolerance only
#     for floats, same type otherwise) to the reference value, and (3) exactly
#     ONE reference parameter satisfies (1)+(2) — zero or >= 2 candidates is
#     never answered;
#   * every B2 hit is audit-traced as {original_parameter, matched_parameter,
#     shared_tokens, overlap_count, value}.
B2_MIN_SHARED_TOKENS = 2
B2_NUMERIC_REL_TOL = 1e-9
B2_NUMERIC_ABS_TOL = 1e-9


def _param_name_tokens(name: Any) -> list[str]:
    """Lowercase word tokens of a parameter name (``_`` and camelCase aware)."""
    if not isinstance(name, str):
        return []
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    tokens: list[str] = []
    seen: set[str] = set()
    for t in re.split(r"[^a-z0-9]+", s.lower()):
        if t and t not in seen:
            seen.add(t)
            tokens.append(t)
    return tokens


def _values_strictly_equal(asked_value: Any, ref_value: Any) -> bool:
    """Strict value equality: numbers by value (tiny float tolerance), else type+value."""
    if asked_value is None or ref_value is None:
        return False
    if isinstance(asked_value, bool) or isinstance(ref_value, bool):
        return isinstance(asked_value, bool) and isinstance(ref_value, bool) and asked_value == ref_value
    if isinstance(asked_value, (int, float)) and isinstance(ref_value, (int, float)):
        a, b = float(asked_value), float(ref_value)
        if math.isnan(a) or math.isnan(b):
            return False
        return math.isclose(a, b, rel_tol=B2_NUMERIC_REL_TOL, abs_tol=B2_NUMERIC_ABS_TOL)
    return type(asked_value) is type(ref_value) and asked_value == ref_value


def _b2_normalized_token_match(
    asked_parameter: Any,
    suggested_value: Any,
    ref_entries: list[tuple[str, Any]],
) -> dict[str, Any] | None:
    """Return the unique B2 match (with shared tokens) or ``None``."""
    if not isinstance(asked_parameter, str) or not asked_parameter:
        return None
    if suggested_value is None:
        return None
    q_tokens = set(_param_name_tokens(asked_parameter))
    if len(q_tokens) < B2_MIN_SHARED_TOKENS:
        return None
    candidates: list[dict[str, Any]] = []
    for rname, rvalue in ref_entries:
        r_tokens = set(_param_name_tokens(rname))
        shared = sorted(q_tokens & r_tokens)
        if len(shared) < B2_MIN_SHARED_TOKENS:
            continue
        if not _values_strictly_equal(suggested_value, rvalue):
            continue
        candidates.append(
            {
                "matched_parameter": rname,
                "shared_tokens": shared,
                "overlap_count": len(shared),
                "value": rvalue,
            }
        )
    if len(candidates) != 1:
        # zero candidates, or ambiguous (>= 2) -> never answer
        return None
    return candidates[0]


def _answers_for_questions(
    questions: list[dict[str, Any]],
    reference_spec: dict[str, Any],
    *,
    b2_matches: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Answer clarify questions from the reference PartSpec.

    1. exact parameter-name match (unchanged original logic);
    2. B2 normalized-token unique match (see guardrails above), with every hit
       appended to ``b2_matches`` as an audit record;
    3. unchanged fallback for parameter-less questions with numeric suggested value.
    """
    ref: dict[str, Any] = {}
    ref_entries: list[tuple[str, Any]] = []
    for p in reference_spec.get("parameters", []) or []:
        if isinstance(p, dict) and "name" in p and "value" in p:
            ref[p["name"]] = p["value"]
            ref_entries.append((p["name"], p["value"]))
    answers: dict[str, Any] = {}
    for q in questions:
        if not isinstance(q, dict):
            continue
        pname = q.get("parameter")
        if isinstance(pname, str) and pname in ref:
            answers[str(q.get("id") or pname)] = ref[pname]
        elif pname is not None and isinstance(pname, str):
            hit = _b2_normalized_token_match(pname, q.get("suggested_value"), ref_entries)
            if hit is not None:
                answers[str(q.get("id") or pname)] = hit["value"]
                if b2_matches is not None:
                    b2_matches.append(
                        {
                            "original_parameter": pname,
                            "matched_parameter": hit["matched_parameter"],
                            "shared_tokens": hit["shared_tokens"],
                            "overlap_count": hit["overlap_count"],
                            "value": hit["value"],
                        }
                    )
        elif pname is None and isinstance(q.get("suggested_value"), (int, float)):
            answers[str(q.get("id"))] = q["suggested_value"]
    return answers


def _gate_failures(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for c in checks or []:
        if c.get("severity") == "gate" and c.get("status") == "fail":
            out.append({"id": c.get("id"), "message": str(c.get("message", ""))[:500]})
    return out


def _compact_contract_records(records: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Whitelist-reduce LLM contract records for the benchmark report (F1.3).

    Only ``step`` / ``parse_ok`` / ``attempt`` / ``transport_attempts`` are always
    kept; ``finish_reason`` / ``has_tool_calls`` are carried when the source record
    has them (``.get()`` so both older and newer orchestrator dicts work). Raw model
    output, prompts, scripts, headers and any secret-like values are never copied.
    """
    out: list[dict[str, Any]] = []
    for r in records or []:
        if not isinstance(r, dict):
            continue
        item: dict[str, Any] = {
            "step": r.get("step"),
            "parse_ok": r.get("parse_ok"),
            "attempt": r.get("attempt"),
            "transport_attempts": r.get("transport_attempts"),
        }
        finish_reason = r.get("finish_reason")
        if finish_reason is not None:
            item["finish_reason"] = str(finish_reason)[:64]
        has_tool_calls = r.get("has_tool_calls")
        if has_tool_calls is not None:
            item["has_tool_calls"] = bool(has_tool_calls)
        out.append(item)
    return out


def run_llm_suite(
    parts: dict[str, dict[str, Any]],
    *,
    settings: Any,
    work_dir: Path,
) -> dict[str, Any]:
    """Run every part EXACTLY ONCE through the single-agent loop (real LLM)."""
    from ais.llm.client import LLMClient
    from ais.pipeline.agent import SingleAgentOrchestrator
    from ais.storage.project_store import ProjectStore

    check_llm_config(settings.llm)
    client = LLMClient(settings.llm)
    store = ProjectStore(work_dir / "projects")
    orch = SingleAgentOrchestrator(
        client,
        store,
        sandbox_config=settings.sandbox,
        max_repair=MAX_REPAIR_ROUNDS,
        max_llm_calls=settings.max_llm_calls,
        max_clarify_questions=settings.max_clarify_questions,
    )

    records: list[dict[str, Any]] = []
    all_b2_matches: list[dict[str, Any]] = []
    first_pass = 0
    post_repair = 0
    t_start = time.perf_counter()

    for part_id, part in parts.items():
        prompt = part["prompt"]
        ref_spec = part["spec"]
        t0 = time.perf_counter()
        rec: dict[str, Any] = {
            "part": part_id,
            "passed": False,
            "outcome": None,
            "state": None,
            "repair_rounds": 0,
            "llm_calls": 0,
            "json_repair_attempts": 0,
            "contract_repair_attempts": 0,
            "clarify_rounds": 0,
            "clarify_questions": 0,
            "first_pass": False,
            "post_repair": False,
            "b2_fuzzy_answer_hits": 0,
            "b2_fuzzy_answer_matches": [],
        }
        part_b2_matches: list[dict[str, Any]] = []
        total_llm = 0
        total_repairs = 0
        total_contract_repairs = 0
        all_contract_records: list[dict[str, Any]] = []
        # True only while orch.generate()/orch.confirm() is running: on an exception the
        # orchestrator's per-request counters (reset at each request start) hold the calls
        # already spent by the in-flight request and must be backfilled into the record.
        request_in_flight = False
        try:
            store.create_project(title=f"benchmark {part_id}", project_id=part_id)
            request_in_flight = True
            res = orch.generate(part_id, prompt)
            request_in_flight = False
            all_contract_records.extend(list(getattr(res, "contract_records", None) or []))
            total_llm += int(res.llm_calls or 0)
            total_repairs += int(res.json_repair_attempts or 0)
            total_contract_repairs += int(getattr(res, "contract_repair_attempts", 0) or 0)
            clarify_rounds = 0
            questions_asked = 0
            while res.state == "CLARIFYING" and clarify_rounds < MAX_CLARIFY_ROUNDS:
                qs = list(res.questions or [])
                questions_asked += len(qs)
                round_b2_matches: list[dict[str, Any]] = []
                answers = _answers_for_questions(qs, ref_spec, b2_matches=round_b2_matches)
                if round_b2_matches:
                    part_b2_matches.extend(round_b2_matches)
                    rec["b2_fuzzy_answer_hits"] = len(part_b2_matches)
                    rec["b2_fuzzy_answer_matches"] = list(part_b2_matches)
                if not answers:
                    rec["clarify_unanswered"] = [{"id": q.get("id"), "parameter": q.get("parameter")} for q in qs]
                    break
                clarify_rounds += 1
                rec["clarify_rounds"] = clarify_rounds
                rec["clarify_questions"] = questions_asked
                request_in_flight = True
                res = orch.confirm(part_id, answers)
                request_in_flight = False
                all_contract_records.extend(list(getattr(res, "contract_records", None) or []))
                total_llm += int(res.llm_calls or 0)
                total_repairs += int(res.json_repair_attempts or 0)
                total_contract_repairs += int(getattr(res, "contract_repair_attempts", 0) or 0)

            passed = bool(res.passed) and res.outcome in ("first_pass", "post_repair")
            repair_rounds = int(res.repair_rounds or 0)
            is_first = passed and repair_rounds == 0
            is_post = passed and repair_rounds <= MAX_REPAIR_ROUNDS
            if is_first:
                first_pass += 1
            if is_post:
                post_repair += 1
            rec.update(
                {
                    "passed": passed,
                    "outcome": res.outcome,
                    "state": res.state,
                    "repair_rounds": repair_rounds,
                    "llm_calls": total_llm,
                    "json_repair_attempts": total_repairs,
                    "contract_repair_attempts": total_contract_repairs,
                    "clarify_rounds": clarify_rounds,
                    "clarify_questions": questions_asked,
                    "first_pass": is_first,
                    "post_repair": is_post,
                    "error_code": res.error_code,
                    "error_message": (res.error_message or None) and str(res.error_message)[:500],
                    "gate_failures": _gate_failures(res.checks),
                    "validation_errors": (res.validation_errors or [])[:10],
                    "repair_log_rounds": len(res.repair_log or []),
                    "checks": {c.get("id"): c.get("status") for c in (res.checks or [])},
                }
            )
        except Exception as exc:  # noqa: BLE001 - a failing part must not abort the suite
            if request_in_flight:
                in_flight_records = list(getattr(orch, "contract_records", []) or [])
                all_contract_records.extend(in_flight_records)
                total_llm += int(getattr(orch, "llm_calls", 0) or 0)
                total_repairs += int(sum(int(r.get("json_repair_attempts", 0) or 0) for r in in_flight_records))
                total_contract_repairs += int(
                    sum(int(r.get("contract_repair_attempts", 0) or 0) for r in in_flight_records)
                )
            rec["llm_calls"] = total_llm
            rec["json_repair_attempts"] = total_repairs
            rec["contract_repair_attempts"] = total_contract_repairs
            rec["error_code"] = getattr(exc, "code", type(exc).__name__)
            rec["error_message"] = str(exc)[:500]
        rec["contract_records"] = _compact_contract_records(all_contract_records)
        rec["b2_fuzzy_answer_hits"] = len(part_b2_matches)
        rec["b2_fuzzy_answer_matches"] = list(part_b2_matches)
        rec["duration_s"] = round(time.perf_counter() - t0, 2)
        records.append(rec)
        all_b2_matches.extend({**m, "part": part_id} for m in part_b2_matches)

    total = len(parts)
    return {
        "skipped": False,
        "total": total,
        "first_pass": first_pass,
        "first_pass_raw": raw_count(first_pass, total),
        "first_pass_percent": round(100.0 * first_pass / total, 2) if total else 0.0,
        "post_repair": post_repair,
        "post_repair_raw": raw_count(post_repair, total),
        "post_repair_percent": round(100.0 * post_repair / total, 2) if total else 0.0,
        "first_pass_meets_bar": first_pass >= QUALIFY_FIRST_PASS[0] and total == QUALIFY_FIRST_PASS[1],
        "post_repair_meets_bar": post_repair >= QUALIFY_POST_REPAIR[0] and total == QUALIFY_POST_REPAIR[1],
        "b2_fuzzy_answer_hits": sum(int(r.get("b2_fuzzy_answer_hits", 0) or 0) for r in records),
        "b2_fuzzy_answer_matches": all_b2_matches,
        "duration_s": round(time.perf_counter() - t_start, 2),
        "records": records,
    }


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Phase 1 M5 benchmark runner skeleton (public / heldout; real LLM only; raw counts)"
    )
    ap.add_argument("--suite", choices=["public", "heldout"], default="public")
    ap.add_argument("--heldout-dir", default=None, help="external PRIVATE directory (required for --suite heldout)")
    ap.add_argument("--manifest", default=str(DEFAULT_HELDOUT_MANIFEST), help="public SHA-256 manifest for held-out files")
    ap.add_argument("--out", default=None, help="write the JSON report to this path")
    ap.add_argument("--dry-run", action="store_true", help="validate inputs + print metadata/config readiness; no execution")
    ap.add_argument("--skip-llm", action="store_true", help="skip LLM part runs; only run deterministic param-edit scoring")
    ap.add_argument("--work-dir", default=None, help="directory for project outputs (default: temp dir)")
    ap.add_argument("--json", action="store_true", help="print full report JSON to stdout")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = load_settings()
    report: dict[str, Any] = {
        "status": "error",
        "suite": args.suite,
        "dry_run": bool(args.dry_run),
        "skip_llm": bool(args.skip_llm),
        "note": "Real-LLM benchmark runner skeleton. Dry-run/--skip-llm never produce LLM scores.",
    }

    try:
        # ---- resolve inputs -------------------------------------------------
        parts_dir: Path
        manifest_info: dict[str, Any] | None = None
        verified_paths: set[str] | None = None
        if args.suite == "heldout":
            if not args.heldout_dir:
                raise BenchmarkError("--suite heldout requires --heldout-dir <external private directory>", code="HELDOUT_DIR_REQUIRED")
            manifest_info = verify_heldout_manifest(Path(args.manifest), Path(args.heldout_dir))
            verified_paths = {f["path"] for f in manifest_info["files"]}
            parts_dir = Path(manifest_info["heldout_dir"])
        else:
            parts_dir = PUBLIC_PARTS_DIR
        suite_doc = load_suite(args.suite, parts_dir, verified_paths)
        prompt_doc = load_prompt_doc(parts_dir)
        meta = build_run_metadata(
            suite=args.suite,
            config=settings.llm,
            prompt_doc=prompt_doc,
            parts_dir=parts_dir,
            extra={"manifest_verification": manifest_info},
        )
        report["metadata"] = meta
        report["parts"] = sorted(suite_doc["parts"].keys())
        readiness = config_readiness(settings.llm)
        report["llm_config_readiness"] = readiness

        # ---- dry run ---------------------------------------------------------
        if args.dry_run:
            report["status"] = "dry_run"
            report["param_edits_available"] = (parts_dir / "param_edits.json").is_file()
            report["executed"] = False
            _emit(report, args)
            return 0

        # ---- param-edit (deterministic, 0 LLM) -------------------------------
        param_report: dict[str, Any]
        if (parts_dir / "param_edits.json").is_file():
            if not args.skip_llm and not readiness["ready"]:
                # fail fast before spending nothing; LLM config is required for the LLM round
                check_llm_config(settings.llm)
            cfg = settings.sandbox
            param_report = run_param_edit_suite(
                parts_dir,
                sandbox_config=cfg,
                artifact_root=(Path(args.work_dir) / "param_edits") if args.work_dir else None,
            )
        else:
            param_report = {
                "suite": "param_edits",
                "available": False,
                "deterministic": True,
                "uses_llm": False,
                "total": 0,
                "passed": 0,
                "raw_count": "not_available (no param_edits.json in parts dir)",
            }
        report["param_edits"] = {k: v for k, v in param_report.items() if k != "groups"}
        report["param_edit_groups"] = param_report.get("groups", [])

        # ---- LLM round -------------------------------------------------------
        if args.skip_llm:
            report["llm_suite"] = {
                "skipped": True,
                "reason": "--skip-llm: deterministic param-edit scoring only (no LLM calls)",
                "total": len(suite_doc["parts"]),
                "first_pass_raw": "not_run (skip-llm)",
                "post_repair_raw": "not_run (skip-llm)",
            }
        else:
            check_llm_config(settings.llm)
            work_dir = Path(args.work_dir) if args.work_dir else Path(_mkdtemp())
            work_dir.mkdir(parents=True, exist_ok=True)
            llm_report = run_llm_suite(suite_doc["parts"], settings=settings, work_dir=work_dir)
            report["llm_suite"] = {k: v for k, v in llm_report.items() if k != "records"}
            report["part_records"] = llm_report["records"]

        report["status"] = "ok"
        _emit(report, args)
        return 0
    except BenchmarkError as exc:
        report["status"] = "error"
        report["error"] = {"code": exc.code, "message": str(exc)}
        _emit(report, args)
        return exc.exit_code
    except LLMConfigError as exc:
        report["status"] = "error"
        report["error"] = {"code": getattr(exc, "code", "LLM_CONFIG_ERROR"), "message": str(exc)}
        _emit(report, args)
        return 3


def _mkdtemp() -> str:
    import tempfile

    return tempfile.mkdtemp(prefix="ais-benchmark-")


def _emit(report: dict[str, Any], args: argparse.Namespace) -> None:
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.json or report.get("status") == "error":
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    # compact human summary (raw counts always included)
    lines = [f"status={report['status']} suite={report['suite']} dry_run={report['dry_run']}"]
    meta = report.get("metadata") or {}
    if meta:
        lines.append(
            f"model={meta.get('model') or '(unset)'} mode={meta.get('mode')} temperature={meta.get('temperature')} "
            f"prompt_version={meta.get('prompt_version')} parts={meta.get('parts_count')}"
        )
    if "param_edits" in report:
        pe = report["param_edits"]
        lines.append(f"param_edits={pe.get('raw_count')} (llm_calls={pe.get('llm_calls', 0)})")
    if "llm_suite" in report:
        ls = report["llm_suite"]
        if ls.get("skipped"):
            lines.append(f"llm_suite=skipped ({ls.get('reason')})")
        else:
            lines.append(
                f"first_pass={ls.get('first_pass_raw')} post_repair={ls.get('post_repair_raw')} "
                f"(raw counts; repairs<=3)"
            )
    lines.append(f"out={args.out or '(stdout summary only)'}")
    print("\n".join(lines))


if __name__ == "__main__":
    sys.exit(main())
