"""W5 tests: public 10-part + private held-out eval-readiness runway.

Covers ``eval/readiness.py`` end to end offline (no LLM, no network, no new
deps):

  * real scan of the public 10-part fixture set (exactly 10 parts, deterministic
    SHA-256 manifest, reproducible root hash);
  * integrity verdicts for single-byte tamper, missing file and extra file;
  * zero-leak private held-out manifest + dry-run readiness report using the
    sensitive sentinel ``SECRET_FLANGE_SPEC_XYZ_991`` (never present in any
    serialized output/assertion);
  * two-rate raw-count summary with separate public/held-out tables, gates
    (8/10 pass, 7/10 fail; 9/10 pass, 8/10 fail), param edits counted
    separately with ``llm_calls == 0``, ``repair_attempts > 3`` rejection and
    mock/dry-run mislabelled as ``is_real_llm_benchmark=True`` rejection.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import PARTS_DIR

ROOT = PARTS_DIR.parents[1]
READINESS = ROOT / "eval" / "readiness.py"

for _p in (str(ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import eval.readiness as rd  # noqa: E402

SENTINEL = "SECRET_FLANGE_SPEC_XYZ_991"
PROMPT_SNIPPET = f"做一块 {SENTINEL} 法兰零件，尺寸 120×60×8 mm"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_private_heldout(base: Path) -> Path:
    """Simulated PRIVATE held-out dir in tmp_path (outside the repo) with sentinels."""
    priv = base / "private_heldout"
    (priv / "scripts").mkdir(parents=True)
    prompts = {
        "prompt_version": "priv-v7",
        "prompts": {
            f"H{i:02d}": f"{PROMPT_SNIPPET}（编号 H{i:02d}，长度 {100 + i} mm）"
            for i in range(1, 11)
        },
    }
    (priv / "prompts.json").write_text(json.dumps(prompts, ensure_ascii=False), encoding="utf-8")
    for i in range(1, 11):
        pid = f"H{i:02d}"
        spec = {
            "schema_version": "1.0",
            "part_type": "custom",
            "title": f"{SENTINEL} title {pid}",
            "summary": f"summary {SENTINEL} {pid} 120x60",
            "parameters": [
                {
                    "name": "length",
                    "value": 100 + i,
                    "unit": "mm",
                    "min": 1,
                    "max": 500,
                    "description": "L",
                    "source": "user",
                    "confirmed": True,
                    "criticality": "critical",
                }
            ],
            "constraints": [],
            "features": [],
            "assumptions": [],
            "open_questions": [],
        }
        data = json.dumps(spec, ensure_ascii=False).encode("utf-8")
        if i == 5:
            # Invalid UTF-8 on purpose: manifest building must only hash bytes
            # and never decode/parse private content.
            data = b"\xff\xfe" + data
        (priv / f"{pid}.json").write_bytes(data)
        (priv / "scripts" / f"{pid}.py").write_text(
            f"# {SENTINEL}\nPARAMS = {{}}\n\ndef build(params):\n    return None\n",
            encoding="utf-8",
        )
    (priv / "param_edits.json").write_text(
        json.dumps(
            {"version": "priv-v7", "note": SENTINEL, "parts": {f"H{i:02d}": [] for i in range(1, 11)}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return priv


def _make_records(n_first: int, n_post: int, total: int = 10, *, field: str = "repair_attempts", calls: int = 2):
    """Build synthetic per-part records with exact first/post-repair counts."""
    assert 0 <= n_first <= n_post <= total
    recs = []
    for i in range(total):
        pid = f"P{i + 1:02d}"
        if i < n_first:
            rec = {
                "part": pid,
                "passed": True,
                "first_pass": True,
                "post_repair": True,
                field: 0,
                "llm_calls": calls,
            }
        elif i < n_post:
            rec = {
                "part": pid,
                "passed": True,
                "first_pass": False,
                "post_repair": True,
                field: 2,
                "llm_calls": calls + 2,
            }
        else:
            rec = {
                "part": pid,
                "passed": False,
                "first_pass": False,
                "post_repair": False,
                field: 3,
                "llm_calls": calls + 5,
            }
        recs.append(rec)
    return recs


def _copy_public(tmp_path: Path, name: str = "parts_copy") -> Path:
    dest = tmp_path / name
    shutil.copytree(PARTS_DIR, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    return dest


# ---------------------------------------------------------------------------
# Public manifest + integrity
# ---------------------------------------------------------------------------


def test_public_manifest_real_scan_exactly_10_deterministic():
    m1 = rd.build_public_manifest(PARTS_DIR)
    m2 = rd.build_public_manifest(PARTS_DIR)
    assert m1 == m2  # deterministic
    assert m1["schema"] == rd.MANIFEST_SCHEMA
    assert m1["suite"] == "public"
    assert m1["part_count"] == 10
    assert m1["parts"] == [f"P{i:02d}" for i in range(1, 11)]
    assert m1["file_count"] == 22  # 10 specs + 10 scripts + prompts.json + param_edits.json
    assert len(m1["entries"]) == 22

    rels = [e["relpath"] for e in m1["entries"]]
    assert rels == sorted(rels)  # deterministic ordering
    for e in m1["entries"]:
        assert set(e) == {"id", "relpath", "sha256", "bytes"}
        assert len(e["sha256"]) == 64
        p = PARTS_DIR / e["relpath"]
        assert p.is_file()
        assert e["bytes"] == p.stat().st_size
        assert e["sha256"] == hashlib.sha256(p.read_bytes()).hexdigest()

    by_rel = {e["relpath"]: e for e in m1["entries"]}
    assert by_rel["P01.json"]["id"] == "P01"
    assert by_rel["scripts/P01.py"]["id"] == "P01"
    assert by_rel["prompts.json"]["id"] == "prompts"
    assert by_rel["param_edits.json"]["id"] == "param_edits"
    assert len(m1["root_sha256"]) == 64
    expected_root = hashlib.sha256(
        "\n".join(f"{e['sha256']}  {e['relpath']}" for e in m1["entries"]).encode("utf-8")
    ).hexdigest()
    assert m1["root_sha256"] == expected_root

    verdict = rd.verify_manifest_integrity(PARTS_DIR, m1)
    assert verdict["ok"] is True
    assert verdict["missing"] == []
    assert verdict["extra"] == []
    assert verdict["mismatched"] == []
    assert verdict["expected_count"] == 22
    assert verdict["actual_count"] == 22
    assert verdict["matched_count"] == 22


def test_public_manifest_requires_exactly_10_parts(tmp_path):
    nine = _copy_public(tmp_path, "parts9")
    (nine / "P10.json").unlink()
    (nine / "scripts" / "P10.py").unlink()
    with pytest.raises(rd.ReadinessError) as ei:
        rd.build_public_manifest(nine)
    assert ei.value.code == "PART_COUNT_MISMATCH"

    missing_script = _copy_public(tmp_path, "parts_missing_script")
    (missing_script / "scripts" / "P03.py").unlink()
    with pytest.raises(rd.ReadinessError) as ei2:
        rd.build_public_manifest(missing_script)
    assert ei2.value.code == "PART_SCRIPT_MISSING"


def test_verify_integrity_detects_tamper_missing_extra(tmp_path):
    work = _copy_public(tmp_path)
    manifest = rd.build_public_manifest(work)
    assert rd.verify_manifest_integrity(work, manifest)["ok"] is True

    # 1) single-byte change -> mismatched (hash changes, no missing/extra)
    p02 = work / "P02.json"
    original = p02.read_bytes()
    p02.write_bytes(bytes([original[0] ^ 0xFF]) + original[1:])
    v = rd.verify_manifest_integrity(work, manifest)
    assert v["ok"] is False
    assert v["missing"] == []
    assert v["extra"] == []
    assert [m["relpath"] for m in v["mismatched"]] == ["P02.json"]
    assert v["mismatched"][0]["expected_sha256"] != v["mismatched"][0]["actual_sha256"]
    assert v["mismatched"][0]["expected_bytes"] == v["mismatched"][0]["actual_bytes"]
    p02.write_bytes(original)
    assert rd.verify_manifest_integrity(work, manifest)["ok"] is True

    # 2) missing file
    script03 = work / "scripts" / "P03.py"
    saved = script03.read_bytes()
    script03.unlink()
    v2 = rd.verify_manifest_integrity(work, manifest)
    assert v2["ok"] is False
    assert v2["missing"] == ["scripts/P03.py"]
    assert v2["extra"] == []
    assert v2["mismatched"] == []
    script03.write_bytes(saved)

    # 3) extra files (unlisted spec + unlisted script) -> extra
    (work / "extra_unlisted.json").write_text("{}", encoding="utf-8")
    (work / "scripts" / "extra_script.py").write_text("# extra\n", encoding="utf-8")
    v3 = rd.verify_manifest_integrity(work, manifest)
    assert v3["ok"] is False
    assert v3["missing"] == []
    assert v3["extra"] == ["extra_unlisted.json", "scripts/extra_script.py"]
    assert v3["mismatched"] == []


# ---------------------------------------------------------------------------
# Private held-out manifest + zero-leak detector
# ---------------------------------------------------------------------------


def test_heldout_manifest_is_zero_leak_with_sentinel(tmp_path):
    priv = _make_private_heldout(tmp_path)
    manifest = rd.build_heldout_manifest(priv)
    assert manifest["schema"] == rd.MANIFEST_SCHEMA
    assert manifest["suite"] == "heldout"
    assert manifest["part_count"] == 10
    assert manifest["parts"] == [f"H{i:02d}" for i in range(1, 11)]
    assert manifest["file_count"] == 22
    assert len(manifest["entries"]) == 22
    for e in manifest["entries"]:
        assert set(e) == {"id", "relpath", "sha256", "bytes"}
        assert len(e["sha256"]) == 64
        assert isinstance(e["bytes"], int) and e["bytes"] > 0
    assert len(manifest["root_sha256"]) == 64

    blob = json.dumps(manifest, ensure_ascii=False)
    assert SENTINEL not in blob
    assert PROMPT_SNIPPET not in blob
    assert "做一块" not in blob
    assert '"title"' not in blob
    assert '"summary"' not in blob
    assert '"parameters"' not in blob
    assert '"prompts":' not in blob
    assert rd.assert_no_heldout_leak(manifest, [SENTINEL, "做一块", PROMPT_SNIPPET]) is True

    # H05.json contains invalid UTF-8 bytes yet no decode happened: hashing still works
    verdict = rd.verify_manifest_integrity(priv, manifest)
    assert verdict["ok"] is True
    assert verdict["matched_count"] == 22


def test_heldout_manifest_refuses_dir_inside_repo():
    with pytest.raises(rd.ReadinessError) as ei:
        rd.build_heldout_manifest(PARTS_DIR)
    assert ei.value.code == "HELDOUT_DIR_NOT_PRIVATE"
    with pytest.raises(rd.ReadinessError) as ei2:
        rd.build_heldout_manifest(ROOT)
    assert ei2.value.code == "HELDOUT_DIR_NOT_PRIVATE"


def test_assert_no_heldout_leak_detects_and_never_echoes_secret():
    clean = {"suite": "heldout", "part_count": 10, "entries": [{"id": "H01", "sha256": "a" * 64}]}
    assert rd.assert_no_heldout_leak(clean, [SENTINEL]) is True

    with pytest.raises(rd.HeldoutLeakError) as ei:
        rd.assert_no_heldout_leak({"note": f"oops {SENTINEL}"}, [SENTINEL])
    assert ei.value.code == "HELDOUT_LEAK_DETECTED"
    assert SENTINEL not in str(ei.value)  # detector error never echoes the secret

    # nested list and dict-key leaks are detected too
    with pytest.raises(rd.HeldoutLeakError):
        rd.assert_no_heldout_leak({"entries": [{"id": "H02", "x": [PROMPT_SNIPPET]}]}, [PROMPT_SNIPPET])
    with pytest.raises(rd.HeldoutLeakError):
        rd.assert_no_heldout_leak({SENTINEL: 1}, [SENTINEL])

    # quoted snippets are caught in JSON-escaped form as well
    quoted = 'flange "secret" spec'
    with pytest.raises(rd.HeldoutLeakError):
        rd.assert_no_heldout_leak({"note": f"leak: {quoted}"}, [quoted])


# ---------------------------------------------------------------------------
# Dry-run readiness report (hashes / counts / version refs / real_llm_calls: 0)
# ---------------------------------------------------------------------------


def test_dry_run_readiness_report_public_and_private_no_leak(tmp_path):
    priv = _make_private_heldout(tmp_path)
    report = rd.build_readiness_report(PARTS_DIR, priv)
    assert report["report_type"] == "readiness_report"
    assert report["schema"] == rd.REPORT_SCHEMA
    assert report["mode"] == "dry_run"
    assert report["is_dry_run"] is True
    assert report["dry_run"] is True
    assert report["is_real_llm_benchmark"] is False
    assert report["llm_benchmark_executed"] is False
    assert report["real_llm_calls"] == 0
    assert report["part_spec_schema_version"] == "1.0"
    assert report["prompt_template_version"] == "m3-v2"
    assert report["prompt_template_hashes"] and all(
        len(h) == 64 for h in report["prompt_template_hashes"].values()
    )
    assert report["public_prompt_version"] == "m5-v1"
    assert report["scoring_rules"]["first_pass_min"] == "8/10"
    assert report["scoring_rules"]["post_repair_min"] == "9/10"
    assert report["scoring_rules"]["max_repair_attempts"] == 3
    assert report["scoring_rules"]["param_edits_llm_calls"] == 0
    assert report["counts"] == {
        "public_parts": 10,
        "public_files": 22,
        "heldout_parts": 10,
        "heldout_files": 22,
    }
    assert report["public"]["configured"] is True
    assert report["public"]["part_count"] == 10
    assert len(report["public"]["root_sha256"]) == 64
    assert report["heldout"]["configured"] is True
    assert report["heldout"]["part_count"] == 10
    assert len(report["heldout"]["root_sha256"]) == 64

    blob = json.dumps(report, ensure_ascii=False)
    assert SENTINEL not in blob
    assert "做一块" not in blob
    assert PROMPT_SNIPPET not in blob
    assert '"title"' not in blob
    assert '"summary"' not in blob
    assert '"parameters"' not in blob
    assert '"prompts":' not in blob
    assert rd.assert_no_heldout_leak(report, [SENTINEL, PROMPT_SNIPPET, "做一块"]) is True

    # without a held-out dir the report is still a valid offline dry-run
    report_pub = rd.build_readiness_report(PARTS_DIR)
    assert report_pub["heldout"]["configured"] is False
    assert report_pub["counts"]["heldout_parts"] == 0
    assert report_pub["counts"]["public_parts"] == 10
    assert report_pub["real_llm_calls"] == 0
    assert report_pub["is_real_llm_benchmark"] is False


def test_cli_dry_run_json_and_out_file(tmp_path):
    priv = _make_private_heldout(tmp_path / "priv_base")
    out = tmp_path / "readiness_report.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(READINESS),
            "--dry-run",
            "--public-dir",
            str(PARTS_DIR),
            "--heldout-dir",
            str(priv),
            "--out",
            str(out),
            "--json",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    doc = json.loads(proc.stdout)
    assert doc["report_type"] == "readiness_report"
    assert doc["is_dry_run"] is True
    assert doc["is_real_llm_benchmark"] is False
    assert doc["real_llm_calls"] == 0
    assert doc["prompt_template_version"] == "m3-v2"
    assert doc["counts"]["public_parts"] == 10
    assert doc["counts"]["heldout_parts"] == 10
    assert SENTINEL not in proc.stdout
    assert "做一块" not in proc.stdout
    assert out.is_file()
    assert json.loads(out.read_text(encoding="utf-8")) == doc
    assert SENTINEL not in out.read_text(encoding="utf-8")

    # compact human mode exits 0 and states real_llm_calls=0
    proc2 = subprocess.run(
        [sys.executable, str(READINESS), "--dry-run", "--public-dir", str(PARTS_DIR)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert "real_llm_calls=0" in proc2.stdout


def test_cli_dry_run_refuses_heldout_inside_repo():
    proc = subprocess.run(
        [
            sys.executable,
            str(READINESS),
            "--dry-run",
            "--heldout-dir",
            str(ROOT / "tests" / "parts"),
            "--json",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 2
    doc = json.loads(proc.stdout)
    assert doc["status"] == "error"
    assert doc["error"]["code"] == "HELDOUT_DIR_NOT_PRIVATE"


# ---------------------------------------------------------------------------
# Two-rate summary (public / held-out separate, raw counts, gates)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "n_first,n_post,expect_first,expect_post",
    [
        (8, 9, True, True),  # 8/10 first pass, 9/10 post repair -> both pass
        (7, 9, False, True),  # 7/10 first fails; 9/10 post passes
        (8, 8, True, False),  # 8/10 first passes; 8/10 post fails
        (7, 8, False, False),  # both fail
    ],
)
def test_summarize_two_rates_gates_and_raw_counts(n_first, n_post, expect_first, expect_post):
    recs = _make_records(n_first, n_post)
    summary = rd.summarize_two_rates(
        {
            "suite": "public",
            "provider": "openai-compatible",
            "records": recs,
            "param_edits": {"total": 20, "passed": 20, "llm_calls": 0},
        },
        is_real_llm_benchmark=True,
    )
    assert summary["suite"] == "public"
    assert summary["first_pass"] == f"{n_first}/10"
    assert summary["post_repair"] == f"{n_post}/10"
    assert summary["first_pass_raw"] == f"{n_first}/10"
    assert summary["post_repair_raw"] == f"{n_post}/10"
    assert summary["first_pass_count"] == n_first
    assert summary["post_repair_count"] == n_post
    assert summary["meets_first_pass_gate"] is expect_first
    assert summary["meets_post_repair_gate"] is expect_post
    assert summary["is_dry_run"] is False
    assert summary["is_real_llm_benchmark"] is True
    assert summary["total_parts"] == 10

    # param edits are reported separately and never mixed into the LLM rates
    pe = summary["param_edits"]
    assert pe["total"] == 20
    assert pe["passed"] == 20
    assert pe["raw"] == "20/20"
    assert pe["llm_calls"] == 0
    assert pe["llm_calls_zero"] is True
    assert pe["included_in_llm_rates"] is False
    assert summary["llm_rates_include_param_edits"] is False
    assert summary["real_llm_calls"] == sum(r["llm_calls"] for r in recs)
    assert summary["param_edits"]["llm_calls"] == 0


def test_summarize_two_rates_accepts_repair_rounds_alias_and_derives_flags():
    recs = _make_records(8, 9, field="repair_rounds")
    s = rd.summarize_two_rates({"suite": "public", "records": recs})
    assert s["first_pass"] == "8/10"
    assert s["post_repair"] == "9/10"
    assert s["is_real_llm_benchmark"] is False  # no provenance claim -> conservative False

    # flags derived from passed + repair_rounds when first_pass/post_repair absent
    derived = []
    for i in range(10):
        derived.append(
            {
                "part": f"P{i + 1:02d}",
                "passed": i < 8,
                "repair_rounds": 0 if i < 8 else 3,
                "llm_calls": 1,
            }
        )
    s2 = rd.summarize_two_rates({"suite": "public", "records": derived})
    assert s2["first_pass"] == "8/10"
    assert s2["post_repair"] == "8/10"
    assert s2["meets_first_pass_gate"] is True
    assert s2["meets_post_repair_gate"] is False


def test_summarize_two_rates_rejects_repair_attempts_over_3():
    recs = _make_records(8, 9)
    recs[0]["repair_attempts"] = 4
    with pytest.raises(rd.ReadinessError) as ei:
        rd.summarize_two_rates({"suite": "public", "records": recs})
    assert ei.value.code == "REPAIR_ATTEMPTS_EXCEEDED"

    recs2 = _make_records(8, 9, field="repair_rounds")
    recs2[9]["repair_rounds"] = 4
    with pytest.raises(rd.ReadinessError) as ei2:
        rd.summarize_two_rates({"suite": "public", "records": recs2})
    assert ei2.value.code == "REPAIR_ATTEMPTS_EXCEEDED"

    # first_pass=True with any repair attempts is inconsistent and rejected
    recs3 = _make_records(8, 9)
    recs3[1]["repair_attempts"] = 1
    with pytest.raises(rd.ReadinessError) as ei3:
        rd.summarize_two_rates({"suite": "public", "records": recs3})
    assert ei3.value.code == "INCONSISTENT_FIRST_PASS"


def test_summarize_two_rates_rejects_mock_or_dryrun_marked_real():
    recs = _make_records(8, 9)
    with pytest.raises(rd.ReadinessError) as ei:
        rd.summarize_two_rates(
            {"suite": "public", "provider": "mock", "is_real_llm_benchmark": True, "records": recs}
        )
    assert ei.value.code == "FAKE_REAL_BENCHMARK_REFUSED"

    with pytest.raises(rd.ReadinessError) as ei2:
        rd.summarize_two_rates(
            {"suite": "public", "dry_run": True, "is_real_llm_benchmark": True, "records": recs}
        )
    assert ei2.value.code == "FAKE_REAL_BENCHMARK_REFUSED"

    runner_report = {
        "status": "ok",
        "suite": "public",
        "dry_run": False,
        "skip_llm": False,
        "metadata": {"provider": "mock", "model": "m"},
        "llm_suite": {"skipped": False},
        "part_records": recs,
        "param_edits": {"total": 20, "passed": 20, "llm_calls": 0},
        "is_real_llm_benchmark": True,
    }
    with pytest.raises(rd.ReadinessError) as ei3:
        rd.summarize_two_rates(runner_report)
    assert ei3.value.code == "FAKE_REAL_BENCHMARK_REFUSED"

    # mock without a real claim is allowed but marked NOT a real benchmark
    mock_summary = rd.summarize_two_rates({"suite": "public", "provider": "mock", "records": recs})
    assert mock_summary["is_real_llm_benchmark"] is False
    assert mock_summary["mock_provider"] is True

    # dry-run without claim yields no fabricated rates
    dry_summary = rd.summarize_two_rates({"suite": "public", "dry_run": True, "records": []})
    assert dry_summary["is_dry_run"] is True
    assert dry_summary["is_real_llm_benchmark"] is False
    assert dry_summary["first_pass"] == "not_run"
    assert dry_summary["meets_first_pass_gate"] is False
    assert dry_summary["meets_post_repair_gate"] is False
    assert dry_summary["real_llm_calls"] == 0


def test_summarize_dry_run_runner_report_not_real():
    report = {
        "status": "dry_run",
        "suite": "public",
        "dry_run": True,
        "skip_llm": False,
        "metadata": {"provider": "openai-compatible", "model": "m"},
        "parts": [f"P{i:02d}" for i in range(1, 11)],
        "executed": False,
    }
    s = rd.summarize_two_rates(report)
    assert s["is_dry_run"] is True
    assert s["is_real_llm_benchmark"] is False
    assert s["first_pass"] == "not_run"
    assert s["real_llm_calls"] == 0


def test_summarize_two_rates_keeps_public_and_heldout_separate():
    multi = {
        "public": {
            "suite": "public",
            "provider": "openai-compatible",
            "records": _make_records(8, 9),
            "param_edits": {"total": 20, "passed": 20, "llm_calls": 0},
        },
        "heldout": {
            "suite": "heldout",
            "provider": "openai-compatible",
            "records": _make_records(6, 8),
            "param_edits": {"total": 10, "passed": 9, "llm_calls": 0},
        },
    }
    out = rd.summarize_two_rates(multi)
    assert out["mixed"] is False
    assert out["suites_reported_separately"] is True
    assert set(out["suites"]) == {"public", "heldout"}
    assert "first_pass" not in out
    assert "post_repair" not in out

    pub, held = out["suites"]["public"], out["suites"]["heldout"]
    assert pub["first_pass"] == "8/10"
    assert pub["post_repair"] == "9/10"
    assert pub["meets_first_pass_gate"] is True
    assert pub["meets_post_repair_gate"] is True
    assert held["first_pass"] == "6/10"
    assert held["post_repair"] == "8/10"
    assert held["meets_first_pass_gate"] is False
    assert held["meets_post_repair_gate"] is False
    assert pub["param_edits"]["raw"] == "20/20"
    assert held["param_edits"]["raw"] == "9/10"


def test_summarize_param_edits_zero_llm_counting():
    recs = _make_records(8, 9)
    pe = {
        "total": 2,
        "passed": 2,
        "llm_calls": 1,
        "groups": [
            {"id": "g1", "passed": True, "llm_calls": 1},
            {"id": "g2", "passed": True, "llm_calls": 0},
        ],
    }
    s = rd.summarize_two_rates({"suite": "public", "records": recs, "param_edits": pe})
    assert s["first_pass"] == "8/10"  # LLM rates unaffected by param edits
    p = s["param_edits"]
    assert p["total"] == 2
    assert p["passed"] == 1  # only the 0-LLM group counts
    assert p["raw"] == "1/2"
    assert p["reported_passed"] == 2
    assert p["llm_calls"] == 1
    assert p["llm_calls_zero"] is False
    assert p["included_in_llm_rates"] is False

    # summary-only dict with llm_calls > 0 cannot count as a zero-LLM pass
    s2 = rd.summarize_two_rates(
        {
            "suite": "public",
            "records": recs,
            "param_edits": {"total": 20, "passed": 20, "llm_calls": 3},
        }
    )
    assert s2["param_edits"]["passed"] == 0
    assert s2["param_edits"]["llm_calls_zero"] is False


def test_summarize_two_rates_runner_report_replay(tmp_path):
    report = {
        "status": "ok",
        "suite": "public",
        "dry_run": False,
        "skip_llm": False,
        "metadata": {"provider": "openai-compatible", "model": "deepseek-v4.1-flash"},
        "llm_suite": {"skipped": False, "total": 10},
        "part_records": _make_records(8, 9),
        "param_edits": {
            "suite": "param_edits",
            "deterministic": True,
            "uses_llm": False,
            "total": 20,
            "passed": 20,
            "llm_calls": 0,
            "raw_count": "20/20 passed",
        },
    }
    s = rd.summarize_two_rates(report)
    assert s["suite"] == "public"
    assert s["first_pass"] == "8/10"
    assert s["post_repair"] == "9/10"
    assert s["is_dry_run"] is False
    assert s["is_real_llm_benchmark"] is True  # positive evidence from runner report
    assert s["real_llm_calls"] > 0
    assert s["param_edits"]["passed"] == 20
    assert s["param_edits"]["llm_calls_zero"] is True

    # CLI --summarize replays the report offline and leaves it untouched
    path = tmp_path / "runner_report.json"
    path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    before = path.read_bytes()
    proc = subprocess.run(
        [sys.executable, str(READINESS), "--summarize", str(path), "--json"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    out = json.loads(proc.stdout)
    assert out["report_type"] == "two_rates_summary"
    assert out["first_pass"] == "8/10"
    assert out["post_repair"] == "9/10"
    assert out["meets_first_pass_gate"] is True
    assert out["meets_post_repair_gate"] is True
    assert path.read_bytes() == before
