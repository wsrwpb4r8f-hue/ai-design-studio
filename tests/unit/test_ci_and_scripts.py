"""Structure/syntax checks for CI workflow, Docker sandbox, Windows spike, FreeCAD A3
reconciliation and the license scanner. Nothing here builds Docker images, installs
packages, runs FreeCAD or executes Windows code — those only happen in CI/hosts."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from conftest import PARTS_DIR

ROOT = PARTS_DIR.parents[1]
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"
DOCKERFILE = ROOT / "docker" / "Dockerfile.sandbox"
DOCKER_README = ROOT / "docker" / "README.md"
SPIKE = ROOT / "scripts" / "spike_windows_appcontainer.py"
LICENSE_SCAN = ROOT / "scripts" / "license_scan.py"
FREECAD_MACRO = ROOT / "scripts" / "freecad_open_check.FCMacro"
FREECAD_CHECK = ROOT / "scripts" / "freecad_a3_check.py"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


# ---------------------------------------------------------------------------
# CI workflow
# ---------------------------------------------------------------------------
def test_ci_yaml_parses_with_yaml_safe_load_and_has_required_jobs():
    doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    # YAML 1.1 parses the key `on` as boolean True in PyYAML
    triggers = doc.get("on", doc.get(True))
    assert isinstance(triggers, dict) and {"push", "pull_request", "workflow_dispatch"} <= set(triggers)
    jobs = doc["jobs"]
    assert {"test-and-compliance", "freecad-a3", "windows-appcontainer-spike"} <= set(jobs)

    def steps_text(job: dict) -> str:
        return json.dumps(job, ensure_ascii=False)

    test_job = jobs["test-and-compliance"]
    assert test_job["runs-on"] == "ubuntu-latest"
    blob = steps_text(test_job)
    assert "pytest" in blob
    assert "docs/schema/validate.py" in blob
    assert "scripts/license_scan.py" in blob
    assert "actions/checkout@v4" in blob and "actions/setup-python@v5" in blob

    # FreeCAD A3 job: pinned official AppImage, no-FUSE extract, offscreen, cache@v4
    fc_job = jobs["freecad-a3"]
    fc_blob = steps_text(fc_job)
    assert "actions/cache@v4" in fc_blob
    assert "--appimage-extract" in fc_blob
    assert "QT_QPA_PLATFORM" in fc_blob and "offscreen" in fc_blob
    assert "scripts/freecad_a3_check.py" in fc_blob
    assert "freecadcmd" in fc_blob
    # pinned version + 64-hex sha256
    sha = str(doc["env"]["FREECAD_APPIMAGE_SHA256"])
    assert len(sha) == 64 and all(c in "0123456789abcdef" for c in sha)
    assert str(doc["env"]["FREECAD_VERSION"]) == "26.3"
    assert "FreeCAD_26.3-Linux-x86_64.AppImage" in str(doc["env"]["FREECAD_APPIMAGE_URL"])
    assert "github.com/FreeCAD/FreeCAD/releases/download/26.3/" in str(doc["env"]["FREECAD_APPIMAGE_URL"])
    # all third-party actions pinned to @v4 (no floating tags)
    for job in jobs.values():
        for step in job["steps"]:
            uses = step.get("uses")
            if uses:
                assert uses.startswith("actions/") and uses.endswith("@v4") or uses.endswith("@v5"), uses

    # Windows AppContainer spike job runs ONLY on a Windows runner
    win_job = jobs["windows-appcontainer-spike"]
    assert win_job["runs-on"] == "windows-latest"
    win_blob = steps_text(win_job)
    assert "scripts/spike_windows_appcontainer.py" in win_blob
    assert "CI Windows runner ONLY" in win_blob or "CI Windows runner" in win_blob


def test_ci_workflow_does_not_push_or_deploy_anything():
    doc = yaml.safe_load(CI_YML.read_text(encoding="utf-8"))
    blob = json.dumps(doc, ensure_ascii=False).lower()
    assert "git push" not in blob
    assert "upload-pages" not in blob and "deploy" not in blob
    assert doc.get("permissions") == {"contents": "read"}


# ---------------------------------------------------------------------------
# Docker sandbox
# ---------------------------------------------------------------------------
def test_dockerfile_sandbox_non_root_and_runner_entrypoint():
    text = DOCKERFILE.read_text(encoding="utf-8")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert any(ln.startswith("FROM python:3.12-slim") for ln in lines)
    users = [ln for ln in lines if ln.upper().startswith("USER ")]
    assert users, "Dockerfile must switch to a non-root USER"
    last_user = users[-1].split(None, 1)[1].strip()
    assert last_user not in ("root", "0", "0:0"), "final USER must be non-root"
    assert "10001" in last_user
    assert any("useradd" in ln and "sandbox" in ln for ln in lines)
    assert any("ais/sandbox/runner.py" in ln for ln in lines)
    assert any(ln.startswith("ENTRYPOINT") and "runner.py" in ln for ln in lines)
    assert "build123d==0.15.*" in text and "nanocct==8.0.*" in text


def test_docker_readme_has_reference_command_with_kernel_isolation():
    text = DOCKER_README.read_text(encoding="utf-8")
    assert "--network=none" in text
    assert "--read-only" in text
    assert "--user 10001:10001" in text
    assert "ais/sandbox/runner.py" in text
    assert "docker build -f docker/Dockerfile.sandbox" in text
    assert "--workdir /work" in text and "--script /work/script.py" in text
    assert "--params /work/params.json" in text
    assert "not built or executed" in text.lower()


# ---------------------------------------------------------------------------
# Windows AppContainer spike
# ---------------------------------------------------------------------------
def test_spike_plan_strict_jobobject_class_9_and_ci_only_marker():
    proc = subprocess.run([sys.executable, str(SPIKE), "--plan"], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    plan = json.loads(proc.stdout)
    assert plan["job_object"]["info_class"] == 9
    assert plan["job_object"]["info_class_name"] == "JOBOBJECT_EXTENDED_LIMIT_INFORMATION"
    assert plan["job_object"]["strict_class_9"] is True
    assert plan["job_object"]["active_process_limit"] == 1
    assert "CI Windows runner 专用" in plan["ci_only"]
    assert set(plan["negative_tests"]) >= {"dns_getaddrinfo", "localhost_ipv4", "localhost_ipv6", "spawn_child_process", "wall_clock_kill"}
    assert plan["appcontainer"]["capabilities"] == []
    assert "Rx" in plan["appcontainer"]["venv_acl"] or "RX" in plan["appcontainer"]["venv_acl"]
    # source also literally encodes class 9 and the outer wall-clock contract
    src = SPIKE.read_text(encoding="utf-8")
    assert "JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9" in src
    assert "JOBOBJECT_EXTENDED_LIMIT_INFORMATION" in src
    assert "TerminateJobObject" in src
    assert "WaitForSingleObject" in src
    assert "ci_only" in src.lower()


def test_spike_honest_skip_on_non_windows(tmp_path):
    if sys.platform.startswith("win"):
        pytest.skip("non-Windows check only")
    report = tmp_path / "spike.json"
    proc = subprocess.run([sys.executable, str(SPIKE), "--report", str(report)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    doc = json.loads(report.read_text(encoding="utf-8"))
    assert doc["status"] == "skipped"
    assert doc["platform"] == sys.platform
    assert "CI Windows runner 专用" in doc["ci_only"]
    assert "skipped" in doc["reason"]


def test_spike_detects_venv_hardlinks(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("spike_mod", SPIKE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    venv = tmp_path / "fake_venv"
    (venv / "Lib" / "site-packages").mkdir(parents=True)
    f1 = venv / "Lib" / "site-packages" / "pkg.py"
    f1.write_text("x = 1\n", encoding="utf-8")
    f2 = venv / "python.exe"
    f2.write_text("binary", encoding="utf-8")
    rep_clean = mod.detect_venv_hardlinks(venv)
    assert rep_clean["exists"] is True
    assert rep_clean["files_scanned"] == 2
    assert rep_clean["hardlinked"] is False and rep_clean["hardlinked_count"] == 0
    assert rep_clean["needs_acl_grant"] == rep_clean["under_user_profile"]
    assert "read+execute" in rep_clean["grant_mode"].lower() or "RX" in rep_clean["grant_mode"]

    # create a hardlink -> detection must flag it with the relative path
    link = venv / "Lib" / "site-packages" / "pkg_hardlink.py"
    os.link(f1, link)
    rep_hl = mod.detect_venv_hardlinks(venv)
    assert rep_hl["hardlinked"] is True
    assert rep_hl["hardlinked_count"] >= 1
    paths = {h["path"] for h in rep_hl["hardlinked_sample"]}
    assert "Lib/site-packages/pkg.py" in paths or "Lib/site-packages/pkg_hardlink.py" in paths
    assert "action_required" in rep_hl

    # missing dir is reported honestly
    rep_missing = mod.detect_venv_hardlinks(tmp_path / "nope")
    assert rep_missing["exists"] is False and "error" in rep_missing


# ---------------------------------------------------------------------------
# FreeCAD A3
# ---------------------------------------------------------------------------
def test_freecad_macro_is_valid_python_syntax():
    src = FREECAD_MACRO.read_text(encoding="utf-8")
    compile(src, str(FREECAD_MACRO), "exec")  # syntax check only (FreeCAD not installed here)
    assert "Part.Shape()" in src and "isValid()" in src and "Volume" in src


def test_freecad_a3_compare_three_criteria():
    import importlib.util

    spec = importlib.util.spec_from_file_location("freecad_a3_mod", FREECAD_CHECK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    ref = {"bbox_size": [100.0, 50.0, 10.0], "volume": 48000.0, "solid_count": 1}
    good_fc = {
        "bbox_min": [0, 0, 0],
        "bbox_max": [100.0, 50.0, 10.0],
        "bbox_size": [100.0, 50.0, 10.0],
        "volume": 48000.0 * 1.0005,  # 0.05% < 0.1%
        "solids": 1,
        "valid": True,
    }
    ok = mod.compare_a3(ref, good_fc)
    assert ok["passed"] is True and all(ok["checks"].values())

    # bbox > 0.01 mm on any axis fails
    bad_bbox = dict(good_fc, bbox_size=[100.02, 50.0, 10.0])
    r = mod.compare_a3(ref, bad_bbox)
    assert r["passed"] is False and r["checks"]["bbox_le_0.01mm"] is False

    # volume > 0.1% fails
    bad_vol = dict(good_fc, volume=48000.0 * 1.002)
    r2 = mod.compare_a3(ref, bad_vol)
    assert r2["passed"] is False and r2["checks"]["volume_rel_le_0.1pct"] is False

    # solid count must be strictly equal
    bad_solids = dict(good_fc, solids=2)
    r3 = mod.compare_a3(ref, bad_solids)
    assert r3["passed"] is False and r3["checks"]["solid_count_equal"] is False

    # invalid shape fails
    invalid = dict(good_fc, valid=False)
    r4 = mod.compare_a3(ref, invalid)
    assert r4["passed"] is False and r4["checks"]["freecad_valid"] is False

    # bbox fallback from min/max
    good_minmax = {"bbox_min": [0, 0, 0], "bbox_max": [100.0, 50.0, 10.0], "volume": 48000.0, "solids": 1, "valid": True}
    assert mod.compare_a3(ref, good_minmax)["passed"] is True
    assert mod.TOL_BBOX_MM == 0.01 and mod.TOL_VOLUME_REL == 0.001


# ---------------------------------------------------------------------------
# License scanner
# ---------------------------------------------------------------------------
def _fixture_root(tmp_path: Path, pyproject: str, notices: str) -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    (root / "THIRD_PARTY_NOTICES.md").write_text(notices, encoding="utf-8")
    return root


CLEAN_PYPROJECT = """
[project]
name = "demo"
dependencies = ["alpha==1.0"]
[project.optional-dependencies]
dev = ["pytest>=8"]
"""

CLEAN_NOTICES = """
# Notices
## 1. Inspirations / provenance ledger
| Source repo | License | Borrowed scope | What we changed |
|---|---|---|---|
| [`foo/bar`](https://x) | **Apache-2.0** | idea | rewritten |
## 2. Runtime dependencies
| Component | Version | License | Notes |
|---|---|---|---|
| `alpha` | 1.0 | **MIT** | core |
| `nanocct` | 8.0 | **LGPL-2.1 + exception** | OCCT bindings |
| Open CASCADE Technology (OCCT) | 8.x | **LGPL-2.1 with Open CASCADE Exception** | external |
| `pytest` | 9.0 | **MIT** | dev runner |
"""


def test_license_scan_on_repo_passes_zero_strong_copyleft():
    import importlib.util

    spec = importlib.util.spec_from_file_location("license_scan_mod", LICENSE_SCAN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    report = mod.scan(ROOT)
    assert report["ok"] is True, report["errors"]
    assert report["gpl_agpl_strong_copyleft_in_main_deps"] == 0
    assert report["strong_copyleft_packages"] == []
    assert report["errors"] == []
    # 11 direct deps (8 runtime + pytest/pyyaml/httpx2 dev) all covered in THIRD_PARTY_NOTICES.md §2
    assert report["direct_dependencies_covered_by_ledger"] == f"{len(report['direct_dependencies'])}/{len(report['direct_dependencies'])}"
    assert set(report["direct_dependencies"]) == {
        "build123d", "nanocct", "trimesh", "numpy", "fastapi", "uvicorn", "pydantic",
        "python-multipart", "pytest", "pyyaml", "httpx2",
    }
    comp_names = {c["name"] for c in report["sbom"]["components"]}
    assert {"build123d", "nanocct", "trimesh", "numpy"} <= comp_names
    assert isinstance(report["raw_summary"], str) and "PASS" in report["raw_summary"]

    proc = subprocess.run([sys.executable, str(LICENSE_SCAN), "--quiet"], cwd=str(ROOT), capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_license_scan_fixture_clean_and_violations(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("license_scan_mod2", LICENSE_SCAN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def meta_map(**overrides):
        base = {
            "alpha": {"version": "1.0", "license": "MIT", "classifiers": [], "requires": []},
            "nanocct": {"version": "8.0", "license": "", "classifiers": [], "requires": []},
            "pytest": {"version": "9.0", "license": "MIT", "classifiers": [], "requires": []},
        }
        base.update(overrides)
        return base

    # clean fixture passes (LGPL with exception allowed; OCCT external row allowed)
    root = _fixture_root(tmp_path / "clean", CLEAN_PYPROJECT, CLEAN_NOTICES)
    rep = mod.scan(root, metadata_map=meta_map())
    assert rep["ok"] is True, rep["errors"]

    # direct dependency missing from the ledger -> consistency error
    bad_notices = CLEAN_NOTICES.replace("| `alpha` | 1.0 | **MIT** | core |\n", "")
    root2 = _fixture_root(tmp_path / "missing", CLEAN_PYPROJECT, bad_notices)
    rep2 = mod.scan(root2, metadata_map=meta_map())
    assert rep2["ok"] is False
    assert any(e["code"] == "LICENSE_LEDGER_MISSING" for e in rep2["errors"])

    # GPL-3.0 direct dependency in the ledger -> violation
    gpl_notices = CLEAN_NOTICES.replace("| `alpha` | 1.0 | **MIT** | core |", "| `alpha` | 1.0 | **GPL-3.0** | core |")
    root3 = _fixture_root(tmp_path / "gpl", CLEAN_PYPROJECT, gpl_notices)
    rep3 = mod.scan(root3, metadata_map=meta_map())
    assert rep3["ok"] is False
    assert rep3["gpl_agpl_strong_copyleft_in_main_deps"] >= 1
    assert any(e["code"] == "GPL_AGPL_IN_MAIN_DEPENDENCY" for e in rep3["errors"])

    # AGPL metadata on a transitive package -> violation even if not in ledger
    agpl_map = meta_map(alpha={"version": "1.0", "license": "AGPL-3.0", "classifiers": [], "requires": ["evil-lib"]},
                        **{"evil-lib": {"version": "0.1", "license": "AGPL-3.0", "classifiers": [], "requires": []}})
    root4 = _fixture_root(tmp_path / "agpl", CLEAN_PYPROJECT, CLEAN_NOTICES)
    rep4 = mod.scan(root4, metadata_map=agpl_map)
    assert rep4["ok"] is False
    assert "evil-lib" in rep4["strong_copyleft_packages"]

    # LGPL without exception/external note -> violation
    weak_notices = CLEAN_NOTICES.replace(
        "| `alpha` | 1.0 | **MIT** | core |",
        "| `alpha` | 1.0 | **LGPL-2.1** | linked statically |",
    )
    root5 = _fixture_root(tmp_path / "weak", CLEAN_PYPROJECT, weak_notices)
    rep5 = mod.scan(root5, metadata_map=meta_map())
    assert rep5["ok"] is False
    assert any(e["code"] == "WEAK_COPYLEFT_WITHOUT_EXCEPTION" or e["code"] == "WEAK_COPYLEFT_NOT_ALLOWED" for e in rep5["errors"])

    # classify_license unit sanity
    assert mod.classify_license("MIT") == "permissive"
    assert mod.classify_license("Apache-2.0") == "permissive"
    assert mod.classify_license("GPL-3.0") == "strong_copyleft"
    assert mod.classify_license("AGPL-3.0-only") == "strong_copyleft"
    assert mod.classify_license("GNU General Public License v3") == "strong_copyleft"
    assert mod.classify_license("LGPL-2.1 with exception") == "weak_copyleft"
    assert mod.classify_license("") == "unknown"
