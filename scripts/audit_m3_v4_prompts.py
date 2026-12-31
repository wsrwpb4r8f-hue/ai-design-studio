#!/usr/bin/env python3
"""Offline audit for the current ``m3-v4`` prompt/schema surface (zero API calls, zero new deps).

What it does
------------
1. ``--write-lock``  Regenerate the lock JSON (default
   ``docs/schema/prompt_lock.m3_v4.json``; SHA-256 snapshot of every public
   prompt constant/rule in ``ais/llm/prompts.py`` plus
   ``docs/schema/part_spec.v1.schema.json``; marked ``not_a_benchmark_score``).
2. ``--verify-lock`` Verify the on-disk prompts/schema against the lock file
   (default: current ``m3-v4`` lock; pass ``--lock-path`` to point at another
   lock, e.g. the frozen historical ``docs/schema/prompt_lock.m3_v3.json`` or
   ``docs/schema/prompt_lock.m3_v2.json``).
   Exit code 0 = PASS, 1 = drift/mismatch (structured ``mismatches`` list).
3. ``--self-check``  Offline R1-R3 positive/negative checks through the
   unmodified v1 ``validate_spec`` (schema + semantic S1-S12).
4. ``--replay-report PATH``  Read-only offline attribution replay of a
   historical benchmark report (e.g. the MegaSeek 2026-12-30 JSON): classifies
   failed parts into R1 / R2 / R3 / max_output_tokens / other, verifies the
   historical raw counts (first_pass / post_repair / param_edits) and flags the
   known P05 old-false-positive risk.

This script proves prompt/schema integrity and replays past failures; it is
NOT a real-LLM benchmark run and never produces a benchmark score.

Historical snapshots: ``docs/schema/prompt_lock.m3_v3.json`` and
``docs/schema/prompt_lock.m3_v2.json`` are kept byte-for-byte unchanged and are
never rewritten by this script unless passed explicitly via ``--lock-path``.

Usage:
    python scripts/audit_m3_v4_prompts.py --verify-lock
    python scripts/audit_m3_v4_prompts.py --verify-lock --lock-path docs/schema/prompt_lock.m3_v3.json
    python scripts/audit_m3_v4_prompts.py --verify-lock --lock-path docs/schema/prompt_lock.m3_v2.json
    python scripts/audit_m3_v4_prompts.py --self-check
    python scripts/audit_m3_v4_prompts.py --replay-report /path/to/report.json
    python scripts/audit_m3_v4_prompts.py --write-lock
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.llm.prompt_lock import (  # noqa: E402
    DEFAULT_LOCK_PATH,
    build_lock_document,
    sha256_file,
    verify_prompt_lock,
    write_lock,
)

PARTS_DIR = REPO_ROOT / "tests" / "parts"
CATEGORIES: tuple[str, ...] = ("R1", "R2", "R3", "max_output_tokens", "other")
PRIMARY_PRIORITY: tuple[str, ...] = ("max_output_tokens", "R1", "R2", "R3", "other")
_TRUNCATION_MARKERS = (
    "finish_reason=length",
    "finish_reason: length",
    "finish_reason='length'",
    "max_output_tokens",
    "max_tokens",
    "max_tokens_exceeded",
    "reasoning_tokens",
    "truncat",
)


# ---------------------------------------------------------------------------
# R1-R3 positive / negative self-check
# ---------------------------------------------------------------------------
def _load_spec(pid: str) -> dict[str, Any]:
    return json.loads((PARTS_DIR / f"{pid}.json").read_text(encoding="utf-8"))


def _observed_errors(structural: list[str], sem: Any) -> list[str]:
    return [str(m) for m in structural] + [f"{e.code}: {e.message}" for e in sem.errors]


def _case(cid: str, rule: str, expect: str, description: str, spec: dict[str, Any], must_contain: list[str]) -> dict[str, Any]:
    from ais.spec import validate_spec

    structural, sem = validate_spec(spec)
    observed = _observed_errors(structural, sem)
    if expect == "pass":
        passed_validation = not structural and bool(sem.ok)
        ok = passed_validation
        detail = "validated (structural=0, semantic ok)" if ok else f"unexpectedly rejected: {observed[:3]}"
    else:
        rejected = bool(structural) or not bool(sem.ok)
        matched = all(any(sub in txt for txt in observed) for sub in must_contain) if must_contain else rejected
        ok = rejected and matched
        detail = f"rejected as expected: {observed[:3]}" if ok else f"expected rejection containing {must_contain}, observed {observed[:4]}"
    return {
        "id": cid,
        "rule": rule,
        "expect": expect,
        "description": description,
        "ok": bool(ok),
        "observed_error_count": len(observed),
        "detail": detail,
    }


def run_r1_r2_r3_self_check() -> dict[str, Any]:
    """Nine offline cases (>=6) covering R1/R2/R3 positive and negative examples."""
    cases: list[dict[str, Any]] = []

    # --- R1: constraints[].id regex ^[a-z][a-z0-9_]{0,31}$ ---
    r1_pos = _load_spec("P01")
    r1_pos["constraints"][0]["id"] = "min_wall_check"
    for a in r1_pos["assumptions"]:
        a["affects"] = ["min_wall_check" if r == "min_wall" else r for r in a["affects"]]
    cases.append(
        _case(
            "R1-positive-min_wall_check",
            "R1",
            "pass",
            "constraints[0].id = 'min_wall_check' (lowercase snake_case) passes schema + semantic",
            r1_pos,
            [],
        )
    )

    for bad_id in ("C1", "C2"):
        r1_neg = _load_spec("P01")
        r1_neg["constraints"][0]["id"] = bad_id
        for a in r1_neg["assumptions"]:
            a["affects"] = [bad_id if r == "min_wall" else r for r in a["affects"]]
        cases.append(
            _case(
                f"R1-negative-{bad_id}",
                "R1",
                "reject",
                f"constraints[0].id = '{bad_id}' (uppercase) must be rejected by the schema pattern",
                r1_neg,
                ["does not match pattern '^[a-z][a-z0-9_]{0,31}$'"],
            )
        )

    # --- R2: feature-level axis only on whitelisted branches ---
    cases.append(
        _case(
            "R2-positive-cylinder-axis",
            "R2",
            "pass",
            "P05 cylinder carries top-level axis='x' (whitelisted branch)",
            _load_spec("P05"),
            [],
        )
    )
    cases.append(
        _case(
            "R2-positive-through_hole-axis",
            "R2",
            "pass",
            "P02 through_hole carries top-level axis='y' (whitelisted branch)",
            _load_spec("P02"),
            [],
        )
    )

    r2_neg_box = _load_spec("P01")
    r2_neg_box["features"][0]["axis"] = "z"
    cases.append(
        _case(
            "R2-negative-box-axis",
            "R2",
            "reject",
            "box feature with top-level axis='z' must fail oneOf",
            r2_neg_box,
            ["oneOf must match exactly 1 branch, matched 0"],
        )
    )

    r2_neg_arr = _load_spec("P09")
    r2_neg_arr["features"][1]["axis"] = "z"
    cases.append(
        _case(
            "R2-negative-box_array-axis",
            "R2",
            "reject",
            "box_array feature with top-level axis='z' must fail oneOf (axis belongs in positions.axis)",
            r2_neg_arr,
            ["oneOf must match exactly 1 branch, matched 0"],
        )
    )

    # --- R3: cylinder/tube base holes ---
    cases.append(
        _case(
            "R3-positive-tube-polar_array",
            "R3",
            "pass",
            "P03 tube base (center bore via inner_diameter) + polar_array bolt circle passes",
            _load_spec("P03"),
            [],
        )
    )

    r3_neg = _load_spec("P03")
    r3_neg["features"][0] = {
        "id": "F1",
        "type": "cylinder",
        "params": {"diameter": {"param": "outer_d"}, "height": {"param": "thickness"}},
    }
    r3_neg["features"].insert(
        1,
        {
            "id": "F3",
            "type": "through_hole",
            "params": {"diameter": {"param": "bore_d"}},
            "positions": {"kind": "explicit_xy", "points": [{"x": {"literal": 0}, "y": {"literal": 0}}]},
        },
    )
    cases.append(
        _case(
            "R3-negative-cylinder-explicit_xy-center-hole",
            "R3",
            "reject",
            "cylinder base + through_hole explicit_xy center hole must fail UNRESOLVED_VALUE",
            r3_neg,
            ["UNRESOLVED_VALUE", "explicit_xy positions require a box base feature"],
        )
    )

    passed = sum(1 for c in cases if c["ok"])
    by_rule: dict[str, dict[str, int]] = {}
    for c in cases:
        bucket = by_rule.setdefault(c["rule"], {"pass": 0, "reject": 0, "total": 0, "ok": 0})
        bucket[c["expect"]] += 1
        bucket["total"] += 1
        bucket["ok"] += int(c["ok"])
    return {
        "ok": passed == len(cases),
        "total": len(cases),
        "passed": passed,
        "by_rule": by_rule,
        "validator": "ais.spec.validate_spec (unmodified v1: JSON Schema + semantic S1-S12)",
        "not_a_benchmark_score": True,
        "cases": cases,
    }


# ---------------------------------------------------------------------------
# Historical report offline attribution replay
# ---------------------------------------------------------------------------
def _error_category(err: dict[str, Any]) -> str | None:
    msg = str(err.get("message", ""))
    code = str(err.get("code", ""))
    if ".id" in msg and "does not match pattern '^[a-z][a-z0-9_]{0,31}$'" in msg:
        return "R1"
    if "features[" in msg and "oneOf must match exactly 1 branch, matched 0" in msg:
        return "R2"
    if code == "UNRESOLVED_VALUE" and (
        "explicit_xy positions require a box base feature" in msg
        or "corners positions require a box base feature" in msg
    ):
        return "R3"
    return None


def _looks_like_max_tokens(text: str) -> bool:
    low = text.lower()
    return any(marker in low for marker in _TRUNCATION_MARKERS)


def _classify_part(record: dict[str, Any]) -> dict[str, Any]:
    """Classify one part record. Returns per-part attribution dict."""
    part = record.get("part")
    first_pass = bool(record.get("first_pass"))
    post_repair = bool(record.get("post_repair"))
    validation_errors = record.get("validation_errors") or []
    error_code = record.get("error_code")
    error_message = str(record.get("error_message") or "")

    categories: list[str] = []
    evidence: list[str] = []

    if not first_pass:
        if _looks_like_max_tokens(error_message) or str(error_code or "").upper() in ("MAX_TOKENS", "MAX_TOKENS_EXCEEDED"):
            categories.append("max_output_tokens")
            evidence.append(error_message or str(error_code))
        for err in validation_errors:
            if not isinstance(err, dict):
                continue
            cat = _error_category(err)
            msg = str(err.get("message", ""))
            if cat is None:
                cat = "other"
            if cat not in categories:
                categories.append(cat)
            evidence.append(f"[{err.get('code')}] {msg}")
        if not categories:
            if error_code or error_message:
                categories.append("other")
                evidence.append(f"{error_code}: {error_message}" if error_code else error_message)
            elif post_repair:
                categories.append("other")
                evidence.append(
                    "first_pass=false but post_repair=true after "
                    f"{record.get('repair_rounds')} repair round(s); per-round failure detail is not retained in the report"
                )
            else:
                categories.append("other")
                evidence.append("failed without structured validation_errors / error_message")

    primary = None
    if not first_pass:
        primary = next((c for c in PRIMARY_PRIORITY if c in categories), "other")

    return {
        "part": part,
        "first_pass": first_pass,
        "post_repair": post_repair,
        "outcome": record.get("outcome"),
        "state": record.get("state"),
        "repair_rounds": record.get("repair_rounds"),
        "llm_calls": record.get("llm_calls"),
        "error_code": error_code,
        "categories": categories if not first_pass else [],
        "primary_category": primary,
        "evidence": evidence,
    }


def replay_report(report_path: str | Path) -> dict[str, Any]:
    """Read-only attribution replay of a historical benchmark report JSON."""
    path = Path(report_path)
    raw = path.read_bytes()
    report = json.loads(raw.decode("utf-8"))
    metadata = report.get("metadata") or {}
    records = report.get("part_records") or []
    llm_suite = report.get("llm_suite") or {}
    param_edits = report.get("param_edits") or {}

    parts = [_classify_part(r) for r in records]
    failed_parts = [p for p in parts if not p["first_pass"]]
    failed_total = len(failed_parts)

    primary_counts = {c: 0 for c in CATEGORIES}
    multilabel_counts = {c: 0 for c in CATEGORIES}
    issue_counts = {c: 0 for c in CATEGORIES}
    for p in failed_parts:
        primary_counts[p["primary_category"]] += 1
        for c in p["categories"]:
            multilabel_counts[c] += 1
    for r in records:
        for err in r.get("validation_errors") or []:
            if not isinstance(err, dict):
                continue
            cat = _error_category(err) or "other"
            issue_counts[cat] += 1

    # Score recomputation + consistency against the report's own summary block.
    total = len(records)
    recomputed_first = f"{sum(1 for r in records if r.get('first_pass'))}/{total}"
    recomputed_post = f"{sum(1 for r in records if r.get('post_repair'))}/{total}"
    pe_total = param_edits.get("total")
    pe_passed = param_edits.get("passed")
    recomputed_param = f"{pe_passed}/{pe_total} passed" if pe_total is not None else None

    reported = {
        "first_pass": llm_suite.get("first_pass_raw"),
        "post_repair": llm_suite.get("post_repair_raw"),
        "param_edits": param_edits.get("raw_count"),
    }
    recomputed = {
        "first_pass": recomputed_first,
        "post_repair": recomputed_post,
        "param_edits": recomputed_param,
    }
    counts_match = all(reported[k] == recomputed[k] for k in reported)
    ints_match = (
        llm_suite.get("first_pass") == sum(1 for r in records if r.get("first_pass"))
        and llm_suite.get("post_repair") == sum(1 for r in records if r.get("post_repair"))
    )
    matches_report = bool(counts_match and ints_match)
    sum_matches_failed = sum(primary_counts.values()) == failed_total

    # ---- risk flags / notes ------------------------------------------------
    flags: list[dict[str, Any]] = []
    p05_parts = [p["part"] for p in parts if p["part"] == "P05"]
    p05_record = next((r for r in records if r.get("part") == "P05"), None)
    if p05_record is not None and p05_record.get("post_repair") and not p05_record.get("first_pass"):
        flags.append(
            {
                "id": "P05_old_false_positive_risk",
                "severity": "warning",
                "parts": p05_parts,
                "message": (
                    "P05 的 post_repair 通过依赖旧 expected_bbox 启发式（多段同轴圆柱取 max(单段高)=60 mm，"
                    "而题面阶梯轴总长=100 mm）；v2 的 100 mm 才是正确形状，v3 被修短到 60 mm 迎合旧校验器。"
                    "因此 P05 历史上记为 post_repair 通过，但不是可确认的几何正确件，存在旧假阳性风险。"
                ),
            }
        )
    historical_tpl = metadata.get("prompt_template_version")
    current_tpl = metadata.get("_current_prompt_version")
    if current_tpl is None:
        try:
            from ais.llm.prompts import PROMPT_VERSION as current_tpl  # type: ignore[no-redef]
        except Exception:  # pragma: no cover
            current_tpl = None
    if historical_tpl and current_tpl and historical_tpl != current_tpl:
        flags.append(
            {
                "id": "historical_prompt_template_version_differs",
                "severity": "note",
                "message": (
                    f"历史报告的 prompt_template_version={historical_tpl!r}，当前仓库 PROMPT_VERSION={current_tpl!r}；"
                    "本回放只对历史失败做离线归因，不把结果回溯改记为当前版本的基准分。"
                ),
            }
        )
    probe = metadata.get("prior_config_probe")
    if isinstance(probe, dict) and probe:
        probe_parts = probe.get("parts") or {}
        contract_errors = sorted(k for k, v in probe_parts.items() if isinstance(v, dict) and v.get("error_code") == "LLM_CONTRACT_ERROR")
        flags.append(
            {
                "id": "prior_config_probe_excluded_from_counts",
                "severity": "note",
                "max_output_tokens": probe.get("max_output_tokens"),
                "parts": sorted(probe_parts),
                "llm_contract_error_parts": contract_errors,
                "message": (
                    "metadata.prior_config_probe 是 max_output_tokens=2048 的配置不兼容探针（隐藏推理吃光输出预算，"
                    f"{','.join(contract_errors) or '部分件'} 报 LLM_CONTRACT_ERROR），已整轮作废，不计入本次 10 件计数；"
                    "本次计分轮 max_output_tokens=16384，max_output_tokens 类失败数为 0。"
                ),
            }
        )
    flags.append(
        {
            "id": "offline_attribution_only",
            "severity": "note",
            "message": "纯离线只读归因回放：零 API 调用、未修改历史报告；不构成任何真实 LLM 基准分。",
        }
    )

    result: dict[str, Any] = {
        "ok": bool(matches_report and sum_matches_failed),
        "not_a_benchmark_score": True,
        "offline_only": True,
        "llm_calls": 0,
        "source_report": {
            "path": str(path),
            "sha256": sha256_file(path),
            "generated_at": metadata.get("generated_at"),
            "model": metadata.get("model"),
            "provider": metadata.get("provider"),
            "prompt_template_version": historical_tpl,
            "prompt_version": metadata.get("prompt_version"),
            "part_count": total,
        },
        "reported_scores": {
            "first_pass_raw": reported["first_pass"],
            "post_repair_raw": reported["post_repair"],
            "param_edits_raw": reported["param_edits"],
        },
        "recomputed_scores": recomputed,
        "matches_report": matches_report,
        "failed_parts_total": failed_total,
        "passed_parts_total": total - failed_total,
        "classification_rules": {
            "R1": "SCHEMA_INVALID: constraints[].id does not match ^[a-z][a-z0-9_]{0,31}$",
            "R2": "SCHEMA_INVALID: features[] oneOf must match exactly 1 branch, matched 0 (forbidden feature-level axis)",
            "R3": "UNRESOLVED_VALUE: explicit_xy/corners positions require a box base feature (cylinder/tube base hole)",
            "max_output_tokens": "truncated / finish_reason=length / token-budget exhaustion",
            "other": "unclassified failure (including post_repair-only parts whose first-pass detail was not retained)",
            "primary_rule": "one category per failed part by priority max_output_tokens > R1 > R2 > R3 > other; sum == failed_parts_total",
        },
        "primary_classification_counts": primary_counts,
        "primary_classification_sum": sum(primary_counts.values()),
        "category_counts_multilabel": multilabel_counts,
        "validation_issue_counts": issue_counts,
        "validation_issues_total": sum(issue_counts.values()),
        "parts": parts,
        "risk_flags": flags,
    }
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Offline m3-v4 prompt/schema audit (no LLM calls).")
    parser.add_argument(
        "--lock-path",
        metavar="PATH",
        default=None,
        help=(
            "Lock file to write/verify (default: current docs/schema/prompt_lock.m3_v4.json; "
            "pass docs/schema/prompt_lock.m3_v2.json to inspect the frozen historical m3-v2 snapshot)"
        ),
    )
    parser.add_argument(
        "--write-lock",
        action="store_true",
        help="Regenerate the lock JSON at --lock-path (default docs/schema/prompt_lock.m3_v4.json)",
    )
    parser.add_argument("--verify-lock", action="store_true", help="Verify prompts/schema against the lock (exit 0=PASS)")
    parser.add_argument("--self-check", action="store_true", help="Run offline R1-R3 positive/negative checks")
    parser.add_argument("--replay-report", metavar="PATH", help="Offline attribution replay of a historical benchmark report JSON")
    parser.add_argument("--out", metavar="PATH", help="Also write the JSON result to this path")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not (args.write_lock or args.verify_lock or args.self_check or args.replay_report):
        parser.print_help()
        return 2

    lock_path = Path(args.lock_path) if args.lock_path else DEFAULT_LOCK_PATH
    payload: dict[str, Any] = {
        "not_a_benchmark_score": True,
        "offline_only": True,
        "lock_path": str(lock_path),
    }
    ok = True

    if args.write_lock:
        doc = write_lock(lock_path)
        payload["write_lock"] = {
            "ok": True,
            "path": str(lock_path),
            "sha256": sha256_file(lock_path),
            "prompt_version": doc["prompt_version"],
        }

    if args.verify_lock:
        verify_result = verify_prompt_lock(lock_path)
        payload["verify_lock"] = verify_result
        ok = ok and bool(verify_result["ok"])

    if args.self_check:
        self_result = run_r1_r2_r3_self_check()
        payload["self_check"] = self_result
        ok = ok and bool(self_result["ok"])

    if args.replay_report:
        replay_result = replay_report(args.replay_report)
        payload["replay_report"] = replay_result
        ok = ok and bool(replay_result["ok"])

    payload["ok"] = ok
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
