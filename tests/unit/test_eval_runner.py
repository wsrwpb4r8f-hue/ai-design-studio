"""Tests for eval/run_benchmark.py (held-out manifest isolation, anti-cheat config,
raw-count reporting) and tests/heldout/ (no private content in repo)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import PARTS_DIR

ROOT = PARTS_DIR.parents[1]
RUNNER = ROOT / "eval" / "run_benchmark.py"
HELDOUT_DIR = ROOT / "tests" / "heldout"

for _p in (str(ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import eval.run_benchmark as rb  # noqa: E402


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_fake_private_set(base: Path, *, parts=("H01",)):
    """Create a throw-away private dir + manifest in tmp_path (never in the repo)."""
    priv = base / "private_heldout"
    (priv / "scripts").mkdir(parents=True)
    prompts = {"prompt_version": "priv-v1", "prompts": {pid: f"private prompt {pid}" for pid in parts}}
    (priv / "prompts.json").write_text(json.dumps(prompts), encoding="utf-8")
    for pid in parts:
        (priv / f"{pid}.json").write_text(json.dumps(_minimal_spec()), encoding="utf-8")
        (priv / "scripts" / f"{pid}.py").write_text("from build123d import *\nPARAMS={}\ndef build(params):\n    return None\n", encoding="utf-8")
    (priv / "param_edits.json").write_text(json.dumps({"version": "priv-v1", "parts": {}}), encoding="utf-8")
    manifest = base / "manifest.sha256"
    lines = [rb.MANIFEST_HEADER]
    for p in sorted(priv.rglob("*")):
        if p.is_file():
            rel = p.relative_to(priv).as_posix()
            lines.append(f"{_sha(p)}  {rel}")
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return priv, manifest


def _minimal_spec():
    return {
        "schema_version": "1.0",
        "part_type": "custom",
        "title": "dummy",
        "summary": "dummy",
        "parameters": [
            {"name": "length", "value": 10, "unit": "mm", "min": 1, "max": 100, "description": "L", "source": "user", "confirmed": True, "criticality": "critical"}
        ],
        "constraints": [],
        "features": [],
        "assumptions": [],
        "open_questions": [],
    }


def test_public_dry_run_reports_metadata_and_raw_count_rules():
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIS_LLM")}
    proc = subprocess.run(
        [sys.executable, str(RUNNER), "--suite", "public", "--dry-run", "--json"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    doc = json.loads(proc.stdout)
    assert doc["status"] == "dry_run"
    assert doc["suite"] == "public"
    assert doc["executed"] is False
    meta = doc["metadata"]
    assert meta["parts_count"] == 10
    assert meta["rounds_per_part"] == 1
    assert meta["temperature"] == 0.0
    assert meta["temperature_fixed_zero"] is True
    assert meta["prompt_version"] == "m5-v1"
    # template version is tracked separately from the suite prompt-text version
    assert meta["prompt_template_version"] == "m3-v3"
    assert len(meta["prompt_sha256"]) == 10
    assert all(len(v) == 64 for v in meta["prompt_sha256"].values())
    assert "prompt_template_hashes" in meta
    assert meta["api_key_configured"] is False
    assert "api_key" not in meta or meta.get("api_key") in (None, "")
    assert meta["scoring_rules"]["qualification"] == {"first_pass_min": "8/10", "post_repair_min": "9/10"}
    assert doc["param_edits_available"] is True
    assert len(doc["parts"]) == 10


def test_dry_run_with_mock_provider_marks_not_ready(monkeypatch):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIS_LLM")}
    env["AIS_LLM_PROVIDER"] = "mock"
    proc = subprocess.run(
        [sys.executable, str(RUNNER), "--suite", "public", "--dry-run", "--json"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0
    doc = json.loads(proc.stdout)
    assert doc["llm_config_readiness"]["ready"] is False
    assert doc["llm_config_readiness"]["error_code"] == "MOCK_PROVIDER_REFUSED"


def test_check_llm_config_rules():
    from ais.llm.client import LLMConfig

    with pytest.raises(rb.BenchmarkConfigError) as e1:
        rb.check_llm_config(LLMConfig(provider="mock", model="m", temperature=0.0))
    assert e1.value.code == "MOCK_PROVIDER_REFUSED"

    with pytest.raises(rb.BenchmarkConfigError) as e2:
        rb.check_llm_config(LLMConfig(mode="cloud", provider="openai-compatible", model="m", api_key="k", temperature=0.7))
    assert e2.value.code == "TEMPERATURE_NOT_FIXED"

    with pytest.raises(rb.BenchmarkConfigError) as e3:
        rb.check_llm_config(LLMConfig(mode="cloud", provider="openai-compatible", model="m", api_key="", temperature=0.0))
    assert e3.value.code == "LLM_CONFIG_ERROR"

    # local brain without key is fine
    rb.check_llm_config(LLMConfig(mode="local", provider="openai-compatible", base_url="http://127.0.0.1:11434/v1", model="qwen", api_key="", temperature=0.0))
    # cloud brain with key is fine
    rb.check_llm_config(LLMConfig(mode="cloud", provider="openai-compatible", model="gpt", api_key="sk-test", temperature=0.0))


def test_metadata_never_contains_api_key():
    from ais.llm.client import LLMConfig

    cfg = LLMConfig(mode="cloud", model="gpt-x", api_key="sk-super-secret-123", temperature=0.0)
    prompt_doc = json.loads((PARTS_DIR / "prompts.json").read_text(encoding="utf-8"))
    meta = rb.build_run_metadata(suite="public", config=cfg, prompt_doc=prompt_doc, parts_dir=PARTS_DIR)
    blob = json.dumps(meta, ensure_ascii=False)
    assert "sk-super-secret-123" not in blob
    assert meta["api_key_configured"] is True


def test_raw_count_is_always_raw_fraction():
    assert rb.raw_count(8, 10) == "8/10"
    assert rb.raw_count(0, 10) == "0/10"
    assert rb.raw_count(20, 20) == "20/20"


def test_shipped_manifest_is_empty_and_rejected(tmp_path):
    with pytest.raises(rb.ManifestError) as ei:
        rb.verify_heldout_manifest(HELDOUT_DIR / "manifest.sha256", tmp_path)
    assert ei.value.code == "HELDOUT_MANIFEST_EMPTY"
    # empty manifest parsing directly as well
    with pytest.raises(rb.ManifestError) as ei2:
        rb.parse_manifest(HELDOUT_DIR / "manifest.sha256")
    assert ei2.value.code == "HELDOUT_MANIFEST_EMPTY"


def test_heldout_dir_inside_repo_is_refused(tmp_path):
    priv, manifest = _make_fake_private_set(tmp_path)
    # a path inside the repository must be refused even with a valid manifest
    with pytest.raises(rb.BenchmarkError) as ei:
        rb.verify_heldout_manifest(manifest, ROOT / "tests" / "parts")
    assert ei.value.code == "HELDOUT_DIR_NOT_PRIVATE"
    with pytest.raises(rb.BenchmarkError) as ei2:
        rb.ensure_private_dir(ROOT)
    assert ei2.value.code == "HELDOUT_DIR_NOT_PRIVATE"


def test_manifest_verify_roundtrip_tamper_and_missing(tmp_path):
    priv, manifest = _make_fake_private_set(tmp_path, parts=("H01", "H02"))
    info = rb.verify_heldout_manifest(manifest, priv)
    assert info["entries_verified"] == 6  # prompts, 2 specs, 2 scripts, param_edits
    verified_paths = {f["path"] for f in info["files"]}
    suite = rb.load_suite("heldout", priv, verified_paths)
    assert sorted(suite["parts"].keys()) == ["H01", "H02"]
    assert suite["prompt_version"] == "priv-v1"

    # tamper one file -> SHA-256 mismatch
    (priv / "H02.json").write_text(json.dumps(_minimal_spec()) + " ", encoding="utf-8")
    with pytest.raises(rb.ManifestError) as ei:
        rb.verify_heldout_manifest(manifest, priv)
    assert ei.value.code == "HELDOUT_SHA256_MISMATCH"

    # missing file -> HELDOUT_FILE_MISSING
    priv2, manifest2 = _make_fake_private_set(tmp_path / "b", parts=("H01",))
    (priv2 / "scripts" / "H01.py").unlink()
    with pytest.raises(rb.ManifestError) as ei2:
        rb.verify_heldout_manifest(manifest2, priv2)
    assert ei2.value.code == "HELDOUT_FILE_MISSING"


def test_manifest_rejects_path_escape_and_malformed(tmp_path):
    bad = tmp_path / "bad.sha256"
    bad.write_text("a" * 64 + "  ../escape.json\n", encoding="utf-8")
    with pytest.raises(rb.ManifestError) as ei:
        rb.parse_manifest(bad)
    assert ei.value.code == "HELDOUT_MANIFEST_ERROR"
    bad2 = tmp_path / "bad2.sha256"
    bad2.write_text("not-a-sha  file.json\n", encoding="utf-8")
    with pytest.raises(rb.ManifestError):
        rb.parse_manifest(bad2)


def test_heldout_part_files_must_be_covered_by_manifest(tmp_path):
    priv, manifest = _make_fake_private_set(tmp_path, parts=("H01", "H02"))
    info = rb.verify_heldout_manifest(manifest, priv)
    # drop H02 entries from the verified set
    partial = {f["path"] for f in info["files"] if "H02" not in f["path"]}
    with pytest.raises(rb.ManifestError) as ei:
        rb.load_suite("heldout", priv, partial)
    assert ei.value.code == "HELDOUT_UNVERIFIED_FILE"


def test_heldout_dir_contains_no_private_prompt_content():
    files = sorted(p.name for p in HELDOUT_DIR.iterdir())
    assert files == ["README.md", "manifest.sha256"]
    text = (HELDOUT_DIR / "README.md").read_text(encoding="utf-8") + (HELDOUT_DIR / "manifest.sha256").read_text(encoding="utf-8")
    # no public or private prompt text leaked into the held-out rules/template
    for w in ("做一块", "做 L 形", "做圆形法兰", "做顶部开口", "做一根阶梯轴"):
        assert w not in text


def test_answers_for_questions_uses_reference_spec_values():
    ref_spec = {"parameters": [{"name": "length", "value": 120}, {"name": "hole_d", "value": 6}]}
    questions = [
        {"id": "Q1", "parameter": "hole_d", "question": "孔径?", "suggested_value": 5},
        {"id": "Q2", "parameter": "unknown_param", "question": "?"},
        {"id": "Q3", "parameter": None, "question": "?", "suggested_value": 3},
    ]
    answers = rb._answers_for_questions(questions, ref_spec)
    assert answers == {"Q1": 6, "Q3": 3}
