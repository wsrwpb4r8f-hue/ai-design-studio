"""pytest wrapper for the Phase 2c Node-side mock-THREE scene-graph test (#140-2).

``tests/node/test_phase2c_app_mock.mjs`` loads the real
``demos/phase2c_assembly/app.js`` in Node 22 with an in-memory mock ``THREE``
+ ``GLTFLoader`` (ESM resolve hook, zero npm/three.js downloads) and a minimal
DOM, drives the joint/explode sliders and the reset button, and asserts:

  * revolute joints are driven by ``node.name`` onto ``node.quaternion``
    (``restQuat * R(axis, angle)``), arm_a / arm_b independent, base untouched;
  * ``node.position`` gets linear-joint travel (mm -> m) + explode offsets;
  * slider limits clamp to the manifest ``range`` ([-90, 90]°, [0, 60] mm);
  * the reset button restores every ``restQuat`` / ``restPos``;
  * zero ``mesh.name`` reads across the whole run (mock Mesh ``.name`` getter
    throws — both arm meshes are named ``arm_b`` like the real GLB's TShape
    reuse quirk).

Honest scope note: this is a Node-side mock scene-graph verification only. It
does NOT render WebGL/GPU pixels and is not a real-browser screenshot
acceptance.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NODE_TEST = ROOT / "tests" / "node" / "test_phase2c_app_mock.mjs"
DEMO_DIR = ROOT / "demos" / "phase2c_assembly"
APP_JS = DEMO_DIR / "app.js"
MANIFEST = DEMO_DIR / "assembly.json"

# Number of node:test pass counts (1 top-level + 4 required + 1 initial pose +
# 1 extra animation smoke = 8) — assert at least the required subtests pass.
MIN_EXPECTED_TESTS = 7


def _find_node() -> Path | None:
    preferred = Path("/workspace/.tools/node22/bin/node")
    if preferred.exists():
        return preferred
    found = shutil.which("node")
    return Path(found) if found else None


def _node_major(node: Path) -> int | None:
    try:
        proc = subprocess.run(
            [str(node), "-p", "process.versions.node.split('.')[0]"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        return int(proc.stdout.strip())
    except ValueError:
        return None


def test_phase2c_node_mock_artifacts_present():
    """The Node test file and the demo artifacts it loads must exist."""
    assert NODE_TEST.is_file(), f"missing {NODE_TEST}"
    assert APP_JS.is_file(), f"missing {APP_JS}"
    assert MANIFEST.is_file(), f"missing {MANIFEST}"

    source = NODE_TEST.read_text(encoding="utf-8")
    # zero third-party dependencies: every import must be a node: builtin
    import_specs = re.findall(r"""(?:from|import)\s+['"]([^'"]+)['"]""", source)
    assert import_specs, "test file should have imports"
    for spec in import_specs:
        assert spec.startswith("node:"), f"unexpected non-builtin import: {spec}"
    assert "node:test" in source
    assert "node:assert/strict" in source
    assert "assembly.json" in source


def test_phase2c_app_mock_three_scene_graph():
    """Run ``node --test tests/node/test_phase2c_app_mock.mjs`` and require exit 0."""
    node = _find_node()
    if node is None:
        pytest.skip("node binary not available (need Node >= 20 for node:test + module.register)")
    major = _node_major(node)
    if major is not None and major < 20:
        pytest.skip(f"node {major} is too old: module.register requires Node >= 20")

    proc = subprocess.run(
        [str(node), "--test", str(NODE_TEST)],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=180,
    )
    assert proc.returncode == 0, (
        f"node --test failed (exit {proc.returncode})\n"
        f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
    )

    out = proc.stdout + proc.stderr
    fail = re.search(r"^[#ℹ]\s+fail\s+(\d+)\s*$", out, re.MULTILINE)
    pass_count = re.search(r"^[#ℹ]\s+pass\s+(\d+)\s*$", out, re.MULTILINE)
    tests_count = re.search(r"^[#ℹ]\s+tests\s+(\d+)\s*$", out, re.MULTILINE)
    assert fail is not None and int(fail.group(1)) == 0, f"TAP summary shows failures:\n{out}"
    assert pass_count is not None and tests_count is not None, f"TAP summary missing:\n{out}"
    assert int(pass_count.group(1)) == int(tests_count.group(1))
    assert int(pass_count.group(1)) >= MIN_EXPECTED_TESTS, f"too few node subtests passed:\n{out}"
    assert "FORBIDDEN mesh.name access" not in out
