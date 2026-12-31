"""Contract tests for the Phase 2c static-GLB + Three.js demo (#134-(b)).

These tests read the demo artifacts as data — the GLB's JSON chunk is read
with the standard library (``struct`` + ``json``; no new dependency, so CI's
``pip install -e ".[dev]"`` can run them), ``generate_demo.py`` is parsed
with ``ast`` and the JS/HTML is checked statically.  They do NOT build
geometry or launch a browser (this sandbox has neither a browser/GPU nor a
vendored three.js; see the demo README for the honest "not rendered in a
browser" note).

Covered contract:
  * ``demo.glb`` exists, is a reasonable size and has ``animations == []``
    (static export, exported once);
  * every ``assembly.json`` node name exists exactly once in the GLB nodes;
  * ``bind_by == "node.name"`` and every node has ``pivot_local_origin: true``;
  * each GLB node ``translation`` (metres) equals its manifest
    ``rest_position`` (mm) / 1000 — i.e. the local origin is the joint pivot;
  * the reused arm geometry really shows the ``mesh.name`` overwrite quirk
    (both arm meshes are named ``arm_b`` while node names stay unique);
  * ``app.js`` binds via ``getObjectByName`` and never by ``mesh.name``;
  * ``generate_demo.py`` parses and contains the static-export / reuse /
    pivot-origin construction; its ``--verify-only`` mode exits 0 when
    ``pygltflib`` is available (the generator's own read-back verifier uses
    ``pygltflib``; it is not a declared project dependency, so that one test
    skips cleanly where it is absent).
"""

from __future__ import annotations

import ast
import json
import re
import struct
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import PARTS_DIR

ROOT = PARTS_DIR.parents[1]
DEMO_DIR = ROOT / "demos" / "phase2c_assembly"
GLB = DEMO_DIR / "demo.glb"
MANIFEST = DEMO_DIR / "assembly.json"
APP_JS = DEMO_DIR / "app.js"
INDEX_HTML = DEMO_DIR / "index.html"
GEN_PY = DEMO_DIR / "generate_demo.py"
README = DEMO_DIR / "README.md"

EXPECTED_NODES = {"base", "arm_a", "arm_b", "slider_a"}
REQUIRED_NODE_FIELDS = {
    "name",
    "kind",
    "pivot_local_origin",
    "joint_type",
    "axis",
    "range",
    "rest_position",
    "explode_vector",
}


def _read_glb_json(path: Path) -> dict:
    """Minimal GLB reader: returns the JSON chunk (stdlib only)."""
    data = path.read_bytes()
    assert len(data) >= 20, "GLB too small"
    magic, version, length = struct.unpack_from("<4sII", data, 0)
    assert magic == b"glTF", f"bad GLB magic: {magic!r}"
    assert version == 2, f"unsupported GLB version: {version}"
    assert length == len(data), f"GLB header length {length} != file size {len(data)}"
    offset = 12
    while offset + 8 <= length:
        chunk_len, chunk_type = struct.unpack_from("<II", data, offset)
        offset += 8
        chunk = data[offset : offset + chunk_len]
        offset += chunk_len
        if chunk_type == 0x4E4F534A:  # 'JSON'
            return json.loads(chunk.decode("utf-8"))
    raise AssertionError("GLB has no JSON chunk")


@pytest.fixture(scope="module")
def manifest() -> dict:
    assert MANIFEST.is_file(), f"missing manifest: {MANIFEST}"
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def gltf() -> dict:
    assert GLB.is_file(), f"missing GLB: {GLB}"
    return _read_glb_json(GLB)


def _node_by_name(gltf: dict, name: str) -> dict:
    matches = [n for n in gltf.get("nodes", []) if n.get("name") == name]
    assert len(matches) == 1, f"expected exactly one GLB node named {name!r}, got {len(matches)}"
    return matches[0]


def _accessor_signature(gltf: dict, mesh_index: int) -> list[int]:
    mesh = gltf["meshes"][mesh_index]
    acc: set[int] = set()
    for prim in mesh.get("primitives", []):
        acc.add(prim["attributes"]["POSITION"])
        if "indices" in prim:
            acc.add(prim["indices"])
    return sorted(acc)


# ---------------------------------------------------------------------------
# Files / manifest contract
# ---------------------------------------------------------------------------
def test_demo_files_exist_and_glb_size_is_reasonable():
    for path in (GLB, MANIFEST, APP_JS, INDEX_HTML, GEN_PY, README):
        assert path.is_file(), f"missing demo file: {path}"
        assert path.stat().st_size > 0, f"empty demo file: {path}"
    size = GLB.stat().st_size
    assert 10_000 <= size <= 5_000_000, f"demo.glb size {size} B out of reasonable range"


def test_manifest_top_level_contract(manifest: dict):
    assert isinstance(manifest.get("schema_version"), str) and manifest["schema_version"]
    assert manifest["glb_file"] == "demo.glb"
    assert manifest["bind_by"] == "node.name"
    assert manifest["units"] == "mm"
    assert isinstance(manifest.get("coord_note"), str) and len(manifest["coord_note"]) > 20
    assert "z-up" in manifest["coord_note"].lower()

    nodes = manifest["nodes"]
    assert isinstance(nodes, list) and len(nodes) >= 4
    names = [n["name"] for n in nodes]
    assert len(names) == len(set(names)), "manifest node names must be unique"
    assert EXPECTED_NODES <= set(names)


def test_manifest_every_node_has_required_fields_and_pivot_local_origin(manifest: dict):
    for node in manifest["nodes"]:
        missing = REQUIRED_NODE_FIELDS - set(node)
        assert not missing, f"node {node.get('name')!r} missing fields {sorted(missing)}"
        assert node["pivot_local_origin"] is True, f"{node['name']}: pivot_local_origin must be True"
        assert node["joint_type"] in {"fixed", "revolute", "linear"}
        assert len(node["rest_position"]) == 3
        assert len(node["explode_vector"]) == 3
        assert all(isinstance(v, (int, float)) for v in node["rest_position"])
        assert all(isinstance(v, (int, float)) for v in node["explode_vector"])
        if node["joint_type"] in {"revolute", "linear"}:
            assert len(node["axis"]) == 3
            assert len(node["range"]) == 2 and node["range"][0] < node["range"][1]
            assert node["axis"] == [0.0, 0.0, 1.0]
        else:
            assert node["axis"] is None and node["range"] is None


def test_manifest_joint_types_cover_fixed_revolute_linear(manifest: dict):
    by_name = {n["name"]: n for n in manifest["nodes"]}
    assert by_name["base"]["joint_type"] == "fixed"
    assert by_name["arm_a"]["joint_type"] == "revolute"
    assert by_name["arm_b"]["joint_type"] == "revolute"
    assert by_name["slider_a"]["joint_type"] == "linear"
    assert by_name["slider_a"]["range"] == [0.0, 60.0]
    assert by_name["arm_a"]["range"] == [-90.0, 90.0]


# ---------------------------------------------------------------------------
# GLB read-back contract
# ---------------------------------------------------------------------------
def test_glb_is_static_with_animations_empty(gltf: dict):
    assert gltf.get("animations", []) == [], "demo.glb must be a static export (animations == [])"
    assert gltf.get("skins", []) == []
    names = [n.get("name") for n in gltf.get("nodes", [])]
    assert len(names) == len(set(names)), f"GLB node names must be unique: {names}"
    assert "assembly" in names


def test_every_manifest_node_exists_exactly_once_in_glb_nodes(gltf: dict, manifest: dict):
    glb_names = [n.get("name") for n in gltf.get("nodes", [])]
    for spec in manifest["nodes"]:
        assert glb_names.count(spec["name"]) == 1, (
            f"{spec['name']!r} must appear exactly once in GLB nodes, got {glb_names.count(spec['name'])}"
        )
        assert _node_by_name(gltf, spec["name"]) is not None


def test_glb_root_node_carries_z_up_to_y_up_rotation(gltf: dict):
    root = _node_by_name(gltf, "assembly")
    rot = root.get("rotation")
    assert rot is not None and len(rot) == 4
    assert rot[0] == pytest.approx(-0.7071067811865476, abs=1e-6)
    assert rot[1] == pytest.approx(0.0, abs=1e-6)
    assert rot[2] == pytest.approx(0.0, abs=1e-6)
    assert rot[3] == pytest.approx(0.7071067811865476, abs=1e-6)


def test_glb_node_translation_equals_joint_pivot_rest_position(gltf: dict, manifest: dict):
    """The local origin is the joint pivot: translation(m) == rest_position(mm)/1000."""
    for spec in manifest["nodes"]:
        node = _node_by_name(gltf, spec["name"])
        t_m = node.get("translation", [0.0, 0.0, 0.0])
        t_mm = [x * 1000.0 for x in t_m]
        for i in range(3):
            assert t_mm[i] == pytest.approx(spec["rest_position"][i], abs=1e-3), (
                f"{spec['name']}: GLB translation {t_mm} mm != pivot rest_position "
                f"{spec['rest_position']} mm (pivot origin offset must be ~0)"
            )
        assert spec.get("pivot_world") == spec["rest_position"]
        # Rest rotation must be identity (joints attached at angle 0 / position 0).
        q = node.get("rotation", [0.0, 0.0, 0.0, 1.0])
        assert abs(abs(q[3]) - 1.0) < 1e-6, f"{spec['name']}: rest quaternion is not identity: {q}"


def test_reused_arm_shows_mesh_name_overwrite_but_unique_node_names(gltf: dict):
    """copy.copy() reuse: shared accessors, mesh.name overwritten, node.name intact."""
    arm_a = _node_by_name(gltf, "arm_a")
    arm_b = _node_by_name(gltf, "arm_b")
    assert "mesh" in arm_a and "mesh" in arm_b
    assert arm_a["mesh"] != arm_b["mesh"]  # one glTF mesh entry per node
    mesh_a = gltf["meshes"][arm_a["mesh"]]
    mesh_b = gltf["meshes"][arm_b["mesh"]]

    # TShape dedupe: both arm meshes point at the exact same buffer accessors.
    sig_a = _accessor_signature(gltf, arm_a["mesh"])
    sig_b = _accessor_signature(gltf, arm_b["mesh"])
    assert sig_a and sig_a == sig_b, "reused arm meshes must share geometry accessors"

    # build123d 0.15.0 overwrites the mesh name of every shared instance with
    # the last instance's name — this is exactly why mesh.name is unusable.
    assert mesh_a.get("name") == "arm_b" and mesh_b.get("name") == "arm_b"
    assert mesh_a.get("name") != "arm_a"
    # ...while node.name stayed unique and correct.
    assert arm_a.get("name") == "arm_a" and arm_b.get("name") == "arm_b"


# ---------------------------------------------------------------------------
# Front-end binding contract (static source review)
# ---------------------------------------------------------------------------
def test_app_js_binds_strictly_by_node_name_and_never_by_mesh_name():
    src = APP_JS.read_text(encoding="utf-8")
    assert "getObjectByName" in src
    assert re.search(r"getObjectByName\(\s*spec\.name\s*\)", src), (
        "app.js must look nodes up with getObjectByName(spec.name)"
    )
    # No mesh-name-based binding anywhere in app.js (comments included).
    assert re.search(r"mesh\s*\.\s*name", src) is None, "app.js must not reference mesh.name"
    assert ".getObjectByName(" in src


def test_app_js_applies_rest_quat_and_explode_position_as_specified():
    src = APP_JS.read_text(encoding="utf-8")
    assert "setFromAxisAngle" in src
    assert "restQuat" in src and "restPos" in src
    assert ".copy(restQuat).multiply(" in src
    assert "addScaledVector(explodeVec, state.explodeFactor)" in src
    assert "node.quaternion" in src and "node.position" in src
    # Play/pause + reset controls exist.
    assert "btn-play" in src and "btn-reset" in src
    assert "bind_by" in src


def test_index_html_is_offline_local_importmap_without_cdn():
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert 'type="importmap"' in html
    assert '"three": "./vendor/three/three.module.js"' in html
    assert '"three/addons/": "./vendor/three/addons/"' in html
    assert '<script type="module" src="./app.js"></script>' in html
    assert "http://" not in html and "https://" not in html
    lowered = html.lower()
    for remote in ("unpkg", "jsdelivr", "cdnjs", "skypack", "esm.sh"):
        assert remote not in lowered, f"index.html must not reference remote CDN {remote!r}"
    assert "未做" in html and "浏览器" in html  # honest note present


def test_generate_demo_py_parses_and_uses_static_export_joints_and_reuse():
    src = GEN_PY.read_text(encoding="utf-8")
    ast.parse(src)  # syntax valid
    assert "export_gltf(" in src
    assert "copy.copy(" in src
    assert "RevoluteJoint(" in src and "LinearJoint(" in src and "RigidJoint(" in src
    assert '"bind_by": "node.name"' in src
    assert "pivot_local_origin" in src
    assert "pygltflib" in src


def test_generate_demo_verify_only_mode_succeeds():
    pytest.importorskip("pygltflib")  # generator verifier uses pygltflib (not a declared project dep)
    proc = subprocess.run(
        [sys.executable, str(GEN_PY), "--verify-only"],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "[generate_demo] VERIFICATION OK" in proc.stdout
    assert '"ok": true' in proc.stdout
    assert '"glb_animations": 0' in proc.stdout


def test_readme_documents_honest_no_browser_verification_and_vendor_steps():
    readme = README.read_text(encoding="utf-8")
    assert "未做" in readme and "浏览器" in readme
    assert "vendor/three" in readme
    assert "http.server" in readme
    assert "node.name" in readme and "mesh.name" in readme
