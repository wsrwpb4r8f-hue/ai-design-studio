"""W1: m3-v4 prompt/schema offline audit, hash lock and historical failure replay.

Covers:
  1. ``verify_prompt_lock`` positive PASS on the committed current lock file and
     structured FAIL on lock tamper / prompt drift / schema single-byte drift.
  2. R1-R3 positive & negative self-check through unmodified v1 validate_spec
     (9 cases: 4 pass, 5 reject).
  3. Offline attribution replay of the historical MegaSeek 2026-12-30 report:
     raw counts (first_pass 0/10, post_repair 1/10, param_edits 20/20) match
     the report, classification sum == failed parts total, P05 old
     false-positive risk flagged.
  4. CLI ``--verify-lock`` exits 0 with structured JSON; ``--lock-path`` can
     point at the frozen historical ``prompt_lock.m3_v3.json`` /
     ``prompt_lock.m3_v2.json`` snapshots (which stay byte-for-byte untouched
     and report drift against live m3-v4).

Pure offline checks: zero LLM/API calls, no benchmark score is produced.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ais.llm import prompt_lock
from ais.llm import prompts as prompts_mod
from ais.llm.prompt_lock import (
    DEFAULT_LOCK_PATH,
    LOCK_TARGETS,
    PROMPT_TEMPLATE_NAMES,
    sha256_file,
    verify_prompt_lock,
)

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "audit_m3_v4_prompts.py"
LEGACY_SCRIPT = ROOT / "scripts" / "audit_m3_v2_prompts.py"
LEGACY_V3_SCRIPT = ROOT / "scripts" / "audit_m3_v3_prompts.py"
SCHEMA_PATH = ROOT / "docs" / "schema" / "part_spec.v1.schema.json"
LOCK_PATH = DEFAULT_LOCK_PATH
HISTORICAL_M3_V3_LOCK_PATH = ROOT / "docs" / "schema" / "prompt_lock.m3_v3.json"
HISTORICAL_M3_V3_LOCK_SHA256 = "f28b6dd32f18795c98fe43ca4a66a909757eea6294b8064763e8f9b5b335bf94"
HISTORICAL_M3_V2_LOCK_PATH = ROOT / "docs" / "schema" / "prompt_lock.m3_v2.json"
HISTORICAL_M3_V2_LOCK_SHA256 = "8f8ce280d3494957ce47a4675dd6eabf9fd59f339294b8a14bd0b5f6f9f8d19b"
HISTORICAL_REPORT = Path("/workspace/downloads/megaseek-benchmark-2026-12-30.json")


def _load_audit_module():
    spec = importlib.util.spec_from_file_location("audit_m3_v2_prompts_w1", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. prompt lock positive / negative
# ---------------------------------------------------------------------------
def test_lock_file_is_complete_and_marked_not_a_benchmark_score():
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    assert lock["not_a_benchmark_score"] is True
    assert lock["prompt_version"] == "m3-v4"
    assert lock["lock_id"] == "m3-v4-prompt-lock"
    assert lock["hash_algorithm"] == "sha256"
    assert "generation_basis" in lock and lock["generation_basis"]["not_a_benchmark_score"] is True
    assert set(lock["targets"]) == set(LOCK_TARGETS)
    assert set(lock["prompt_hashes"]) == set(PROMPT_TEMPLATE_NAMES)
    assert lock["schema"]["path"] == "docs/schema/part_spec.v1.schema.json"
    assert len(lock["schema"]["sha256"]) == 64
    for name in LOCK_TARGETS:
        assert len(lock["targets"][name]["sha256"]) == 64, name
    # schema lock equals current schema file hash
    assert lock["schema"]["sha256"] == sha256_file(SCHEMA_PATH)
    # registry hashes equal live prompt_hashes()
    for name, digest in prompts_mod.prompt_hashes().items():
        assert lock["prompt_hashes"][name] == digest, name


def test_verify_prompt_lock_positive_pass():
    res = verify_prompt_lock(LOCK_PATH)
    assert res["ok"] is True, res["mismatches"]
    assert res["mismatches"] == []
    assert res["not_a_benchmark_score"] is True
    assert res["prompt_version"] == "m3-v4"
    assert res["lock_sha256"] == sha256_file(LOCK_PATH)
    for target in ("prompt_version", *LOCK_TARGETS, "prompt_hashes", "schema"):
        assert target in res["checked"], target


def test_verify_prompt_lock_missing_and_malformed_lock_are_structured(tmp_path):
    missing = verify_prompt_lock(tmp_path / "does-not-exist.json")
    assert missing["ok"] is False
    assert missing["mismatches"][0]["reason"] == "lock_missing"

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    invalid = verify_prompt_lock(bad_json)
    assert invalid["ok"] is False
    assert invalid["mismatches"][0]["reason"] == "lock_invalid_json"

    malformed = tmp_path / "malformed.json"
    malformed.write_text("{}", encoding="utf-8")
    mal = verify_prompt_lock(malformed)
    assert mal["ok"] is False
    assert mal["mismatches"][0]["reason"] == "lock_malformed"


def test_verify_prompt_lock_detects_single_byte_lock_tamper(tmp_path):
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    original = lock["targets"]["REPAIR_PROMPT"]["sha256"]
    tampered = original[:-1] + ("0" if original[-1] != "0" else "1")
    assert tampered != original
    lock["targets"]["REPAIR_PROMPT"]["sha256"] = tampered
    tampered_path = tmp_path / "prompt_lock.tampered.json"
    tampered_path.write_text(json.dumps(lock, ensure_ascii=False, indent=2), encoding="utf-8")

    res = verify_prompt_lock(tampered_path)
    assert res["ok"] is False
    hits = [m for m in res["mismatches"] if m["target"] == "REPAIR_PROMPT"]
    assert hits, res["mismatches"]
    assert hits[0]["reason"] == "sha256_mismatch"
    assert hits[0]["expected"] == tampered
    assert hits[0]["actual"] == original


def test_verify_prompt_lock_detects_prompt_constant_drift(monkeypatch):
    with monkeypatch.context() as mp:
        mp.setattr(prompts_mod, "REPAIR_PROMPT", prompts_mod.REPAIR_PROMPT + " ")
        res = verify_prompt_lock(LOCK_PATH)
    assert res["ok"] is False
    hit = [m for m in res["mismatches"] if m["target"] == "REPAIR_PROMPT"]
    assert hit and hit[0]["reason"] == "sha256_mismatch"

    with monkeypatch.context() as mp:
        mp.setattr(prompts_mod, "PART_SPEC_RULES", prompts_mod.PART_SPEC_RULES.replace("R1.", "R1 ", 1))
        res2 = verify_prompt_lock(LOCK_PATH)
    assert res2["ok"] is False
    hit2 = [m for m in res2["mismatches"] if m["target"] == "PART_SPEC_RULES"]
    assert hit2 and hit2[0]["reason"] == "sha256_mismatch"

    # after monkeypatch is undone the lock verifies again
    assert verify_prompt_lock(LOCK_PATH)["ok"] is True


def test_verify_prompt_lock_detects_prompt_version_drift(monkeypatch):
    with monkeypatch.context() as mp:
        mp.setattr(prompts_mod, "PROMPT_VERSION", "m3-v5")
        res = verify_prompt_lock(LOCK_PATH)
    assert res["ok"] is False
    reasons = {(m["target"], m["reason"]) for m in res["mismatches"]}
    assert ("prompt_version", "prompt_version_mismatch") in reasons
    assert ("PROMPT_VERSION", "value_mismatch") in reasons


def test_verify_prompt_lock_detects_schema_single_byte_drift(tmp_path):
    copy_path = tmp_path / "part_spec.v1.schema.json"
    shutil.copyfile(SCHEMA_PATH, copy_path)
    # untouched copy still passes
    assert verify_prompt_lock(LOCK_PATH, schema_path=copy_path)["ok"] is True

    raw = copy_path.read_bytes()
    assert b"v1.0" in raw
    mutated = raw.replace(b"v1.0", b"v1.1", 1)
    assert len(mutated) == len(raw) and mutated != raw
    copy_path.write_bytes(mutated)

    res = verify_prompt_lock(LOCK_PATH, schema_path=copy_path)
    assert res["ok"] is False
    hits = [m for m in res["mismatches"] if m["target"] == "schema"]
    assert hits and hits[0]["reason"] == "sha256_mismatch"
    assert hits[0]["expected"] == sha256_file(SCHEMA_PATH)
    assert hits[0]["actual"] != hits[0]["expected"]


# ---------------------------------------------------------------------------
# 2. R1-R3 positive / negative self-check
# ---------------------------------------------------------------------------
def test_r1_r2_r3_self_check_all_cases_hit():
    mod = _load_audit_module()
    res = mod.run_r1_r2_r3_self_check()
    assert res["ok"] is True, [c for c in res["cases"] if not c["ok"]]
    assert res["total"] >= 6
    assert res["passed"] == res["total"]
    for rule in ("R1", "R2", "R3"):
        bucket = res["by_rule"][rule]
        assert bucket["pass"] >= 1 and bucket["reject"] >= 1, bucket
        assert bucket["ok"] == bucket["total"], bucket
    ids = {c["id"] for c in res["cases"]}
    for expected_id in (
        "R1-positive-min_wall_check",
        "R1-negative-C1",
        "R1-negative-C2",
        "R2-positive-cylinder-axis",
        "R2-negative-box-axis",
        "R2-negative-box_array-axis",
        "R3-positive-tube-polar_array",
        "R3-negative-cylinder-explicit_xy-center-hole",
    ):
        assert expected_id in ids, expected_id


# ---------------------------------------------------------------------------
# 3. historical report offline attribution replay
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not HISTORICAL_REPORT.exists(), reason="historical MegaSeek report JSON not present")
def test_offline_replay_attribution_matches_historical_report():
    mod = _load_audit_module()
    sha_before = hashlib.sha256(HISTORICAL_REPORT.read_bytes()).hexdigest()

    res = mod.replay_report(HISTORICAL_REPORT)

    # read-only guarantee
    assert hashlib.sha256(HISTORICAL_REPORT.read_bytes()).hexdigest() == sha_before

    assert res["ok"] is True
    assert res["not_a_benchmark_score"] is True
    assert res["offline_only"] is True
    assert res["llm_calls"] == 0

    assert res["reported_scores"] == {
        "first_pass_raw": "0/10",
        "post_repair_raw": "1/10",
        "param_edits_raw": "20/20 passed",
    }
    assert res["recomputed_scores"] == {
        "first_pass": "0/10",
        "post_repair": "1/10",
        "param_edits": "20/20 passed",
    }
    assert res["matches_report"] is True

    # classification sum == actual failed part total
    assert res["failed_parts_total"] == 10
    primary = res["primary_classification_counts"]
    assert primary == {"R1": 8, "R2": 0, "R3": 1, "max_output_tokens": 0, "other": 1}
    assert res["primary_classification_sum"] == sum(primary.values()) == res["failed_parts_total"]

    # multi-label & issue-level transparency
    assert res["category_counts_multilabel"] == {"R1": 8, "R2": 2, "R3": 1, "max_output_tokens": 0, "other": 1}
    assert res["validation_issue_counts"] == {"R1": 11, "R2": 4, "R3": 1, "max_output_tokens": 0, "other": 0}
    assert res["validation_issues_total"] == 16

    parts = {p["part"]: p for p in res["parts"]}
    assert set(parts) == {f"P{i:02d}" for i in range(1, 11)}
    assert parts["P01"]["primary_category"] == "R1"
    assert parts["P02"]["categories"] == ["R1", "R2"]
    assert parts["P03"]["primary_category"] == "R3"
    assert parts["P04"]["primary_category"] == "R1"
    assert parts["P05"]["primary_category"] == "other"
    assert parts["P05"]["post_repair"] is True and parts["P05"]["first_pass"] is False
    assert parts["P09"]["categories"] == ["R1", "R2"]
    assert parts["P10"]["primary_category"] == "R1"
    assert all(p["primary_category"] == "R1" for pid, p in parts.items() if pid in ("P06", "P07", "P08"))

    flag_ids = {f["id"] for f in res["risk_flags"]}
    assert "P05_old_false_positive_risk" in flag_ids
    assert "prior_config_probe_excluded_from_counts" in flag_ids
    assert "offline_attribution_only" in flag_ids
    p05_flag = next(f for f in res["risk_flags"] if f["id"] == "P05_old_false_positive_risk")
    assert "expected_bbox" in p05_flag["message"] and "60" in p05_flag["message"] and "100" in p05_flag["message"]


# ---------------------------------------------------------------------------
# 4. CLI
# ---------------------------------------------------------------------------
def test_cli_verify_lock_returns_0_and_structured_json():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--verify-lock"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["verify_lock"]["ok"] is True
    assert payload["verify_lock"]["mismatches"] == []
    assert payload["verify_lock"]["prompt_version"] == "m3-v4"


def test_historical_m3_v3_lock_snapshot_is_preserved_byte_for_byte():
    assert HISTORICAL_M3_V3_LOCK_PATH.is_file()
    assert sha256_file(HISTORICAL_M3_V3_LOCK_PATH) == HISTORICAL_M3_V3_LOCK_SHA256
    lock = json.loads(HISTORICAL_M3_V3_LOCK_PATH.read_text(encoding="utf-8"))
    assert lock["lock_id"] == "m3-v3-prompt-lock"
    assert lock["prompt_version"] == "m3-v3"


def test_cli_verify_lock_lock_path_inspects_frozen_m3_v3_snapshot():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--verify-lock", "--lock-path", str(HISTORICAL_M3_V3_LOCK_PATH)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 1, proc.stderr + proc.stdout
    payload = json.loads(proc.stdout)
    verify = payload["verify_lock"]
    assert verify["prompt_version"] == "m3-v3"
    assert verify["lock_sha256"] == HISTORICAL_M3_V3_LOCK_SHA256
    assert verify["ok"] is False
    assert verify["mismatches"]


def test_historical_m3_v2_lock_snapshot_is_preserved_byte_for_byte():
    assert HISTORICAL_M3_V2_LOCK_PATH.is_file()
    assert sha256_file(HISTORICAL_M3_V2_LOCK_PATH) == HISTORICAL_M3_V2_LOCK_SHA256
    lock = json.loads(HISTORICAL_M3_V2_LOCK_PATH.read_text(encoding="utf-8"))
    assert lock["lock_id"] == "m3-v2-prompt-lock"
    assert lock["prompt_version"] == "m3-v2"


def test_cli_verify_lock_lock_path_inspects_frozen_m3_v2_snapshot():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--verify-lock", "--lock-path", str(HISTORICAL_M3_V2_LOCK_PATH)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 1, proc.stderr + proc.stdout
    payload = json.loads(proc.stdout)
    verify = payload["verify_lock"]
    assert verify["prompt_version"] == "m3-v2"
    assert verify["lock_sha256"] == HISTORICAL_M3_V2_LOCK_SHA256
    assert verify["ok"] is False
    assert verify["mismatches"]


def test_legacy_audit_script_name_delegates_to_current_audit():
    proc = subprocess.run(
        [sys.executable, str(LEGACY_SCRIPT), "--verify-lock"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["verify_lock"]["prompt_version"] == "m3-v4"
    assert payload["verify_lock"]["mismatches"] == []


def test_legacy_v3_audit_script_name_delegates_to_current_audit():
    proc = subprocess.run(
        [sys.executable, str(LEGACY_V3_SCRIPT), "--verify-lock"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["verify_lock"]["prompt_version"] == "m3-v4"
    assert payload["verify_lock"]["mismatches"] == []


def test_cli_self_check_returns_0():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--self-check"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["self_check"]["ok"] is True
    assert payload["self_check"]["total"] >= 6


@pytest.mark.skipif(not HISTORICAL_REPORT.exists(), reason="historical MegaSeek report JSON not present")
def test_cli_replay_report_returns_0():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--replay-report", str(HISTORICAL_REPORT)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    replay = payload["replay_report"]
    assert replay["matches_report"] is True
    assert replay["primary_classification_sum"] == replay["failed_parts_total"] == 10
