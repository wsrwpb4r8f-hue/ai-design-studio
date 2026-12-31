"""Offline vendoring verification for the Phase 2c Three.js 3D preview demo.

These tests prove the static-GLB demo under ``demos/phase2c_assembly/`` is
100% self-contained offline (no CDN / network fetch at page load) and that the
vendored **three.js 0.188.0 (MIT)** files are intact and usable:

  1. ``index.html`` and ``app.js`` contain zero ``http://`` / ``https://``
     imports or CDN links; the importmap maps ``three`` and ``three/addons/``
     to local ``./vendor/three/`` files and every transitive JS import inside
     ``vendor/three/`` resolves to a local file.
  2. ``vendor/VENDOR_MANIFEST.json`` lists every vendored file with exact
     version ``0.188.0`` (revision 188), upstream npm/unpkg provenance URLs,
     byte size, SHA-256 and SPDX ``MIT``; every byte size and SHA-256 matches
     the file on disk and the verbatim upstream MIT ``LICENSE`` is in the tree.
  3. ``THIRD_PARTY_NOTICES.md`` registers three.js 0.188.0, MIT, upstream links
     and the SHA-256 of every vendored file.
  4. Zero ``mesh.name`` regression in ``app.js`` (node.name binding only) and
     ``node --check app.js`` exits 0 (skipped cleanly if Node is unavailable).
  5. Node 22 imports the local vendored ES modules (three.module.js -> three.core.js,
     GLTFLoader, OrbitControls, BufferGeometryUtils, SkeletonUtils) with an
     in-memory resolve hook and the real vendored ``GLTFLoader`` parses the
     real ``demo.glb`` (4 node.name targets, 0 animations) — no npm install.
  6. A local ``python -m http.server`` explicitly bound to ``127.0.0.1``
     serves every ``.js`` / ``.glb`` (and the HTML/JSON/LICENSE) route with
     HTTP 200 and exact byte sizes; on Linux ``/proc/net/tcp`` confirms the
     listening IPv4 address is loopback ``0100007F`` (127.0.0.1), not 0.0.0.0.

Honest scope note: these tests do NOT launch a browser/GPU or take WebGL
screenshots. Real-browser pixel rendering remains unverified in this sandbox.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEMO_DIR = ROOT / "demos" / "phase2c_assembly"
VENDOR_DIR = DEMO_DIR / "vendor"
MANIFEST_PATH = VENDOR_DIR / "VENDOR_MANIFEST.json"
INDEX_HTML = DEMO_DIR / "index.html"
APP_JS = DEMO_DIR / "app.js"
README = DEMO_DIR / "README.md"
NOTICES = ROOT / "THIRD_PARTY_NOTICES.md"
GLB = DEMO_DIR / "demo.glb"

EXPECTED_VERSION = "0.188.0"
EXPECTED_REVISION = "188"
EXPECTED_FILE_COUNT = 7  # 6 JS ES modules + upstream LICENSE
CDN_MARKERS = ("unpkg", "jsdelivr", "cdnjs", "skypack", "esm.sh")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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


def _strip_js_comments(source: str) -> str:
    """Remove // line comments and /* ... */ block comments, keeping JS strings."""
    token_re = re.compile(
        r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|//[^\n]*|/\*.*?\*/""",
        re.DOTALL,
    )
    return token_re.sub(lambda m: m.group(1) or "", source)


def _extract_import_specifiers(source: str) -> set[str]:
    """Collect real static/dynamic import specifiers from JS source.

    Comments and string literals are ignored — only import/export declarations
    (anchored at statement start) and dynamic ``import('...')`` calls count, so
    documentation examples like ``from 'https://...'`` inside a template string
    are not mistaken for module imports.
    """
    code = _strip_js_comments(source)
    specs: set[str] = set()
    # Static import/export declarations (may span multiple lines):
    #   import { ... } from 'spec';
    #   export { ... } from 'spec';
    for m in re.finditer(
        r"""^[ \t]*(?:import|export)\b[^;]*?\bfrom\s*['"]([^'"]+)['"]""",
        code,
        re.MULTILINE | re.DOTALL,
    ):
        specs.add(m.group(1))
    # Side-effect import 'spec';
    for m in re.finditer(r"""^[ \t]*import\s+['"]([^'"]+)['"]""", code, re.MULTILINE):
        specs.add(m.group(1))
    # Dynamic import('spec') calls.
    for m in re.finditer(r"""\bimport\s*\(\s*['"]([^'"]+)['"]\s*\)""", code):
        specs.add(m.group(1))
    return specs


def _parse_importmap(html: str) -> dict[str, str]:
    m = re.search(r'<script\s+type="importmap">\s*(\{.*?\})\s*</script>', html, re.DOTALL)
    assert m is not None, "index.html must contain a <script type=\"importmap\"> JSON block"
    data = json.loads(m.group(1))
    imports = data.get("imports")
    assert isinstance(imports, dict) and imports, "importmap.imports must be a non-empty object"
    return imports


def _resolve_local_specifier(spec: str, base_dir: Path, imports: dict[str, str]) -> Path:
    """Resolve an import specifier to an on-disk file inside DEMO_DIR/VENDOR_DIR."""
    if spec == "three":
        return (DEMO_DIR / imports["three"]).resolve()
    if spec.startswith("three/addons/"):
        prefix = imports["three/addons/"]
        return (DEMO_DIR / (prefix + spec[len("three/addons/") :])).resolve()
    if spec.startswith("./") or spec.startswith("../"):
        return (base_dir / spec).resolve()
    raise AssertionError(f"non-local / unexpected import specifier: {spec!r}")


@pytest.fixture(scope="module")
def vendor_manifest() -> dict:
    assert MANIFEST_PATH.is_file(), f"missing vendor manifest: {MANIFEST_PATH}"
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. Zero external URLs / CDN imports; importmap and transitive local closure
# ---------------------------------------------------------------------------
def test_index_html_and_app_js_have_zero_external_urls_or_cdn_links():
    html = INDEX_HTML.read_text(encoding="utf-8")
    js = APP_JS.read_text(encoding="utf-8")

    for name, text in (("index.html", html), ("app.js", js)):
        lowered = text.lower()
        assert "http://" not in lowered, f"{name} must not contain http:// URLs"
        assert "https://" not in lowered, f"{name} must not contain https:// URLs"
        for marker in CDN_MARKERS:
            assert marker not in lowered, f"{name} must not reference remote CDN {marker!r}"
        assert not re.search(r"""(?:import|from)\s*\(?\s*['"]//""", text), (
            f"{name} must not use protocol-relative // imports"
        )

    # Local importmap maps bare 'three' specifiers to vendored local files.
    imports = _parse_importmap(html)
    assert imports.get("three") == "./vendor/three/three.module.js"
    assert imports.get("three/addons/") == "./vendor/three/addons/"
    for spec, target in imports.items():
        assert target.startswith("./vendor/"), f"importmap {spec!r} -> {target!r} is not under ./vendor/"
        resolved = (DEMO_DIR / target).resolve()
        assert resolved.is_relative_to(DEMO_DIR.resolve()), f"importmap target escapes demo dir: {target}"
        if target.endswith("/"):
            assert resolved.is_dir(), f"missing vendored addons dir: {target}"
        else:
            assert resolved.is_file(), f"missing vendored module: {target}"

    # Every src/href in index.html is local and exists.
    for m in re.finditer(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", html):
        value = m.group(1)
        assert not value.lower().startswith(("http://", "https://", "//")), (
            f"index.html references remote asset: {value!r}"
        )
        if value.startswith("./"):
            assert (DEMO_DIR / value).resolve().is_file(), f"index.html local asset missing: {value}"

    # Every import in app.js resolves locally (bare 'three' via importmap,
    # or direct ./vendor/... relative fallback). None may be remote.
    app_specs = _extract_import_specifiers(js)
    assert "three" in app_specs, "app.js should import the bare 'three' specifier (mapped by importmap)"
    assert "three/addons/loaders/GLTFLoader.js" in app_specs
    assert "./vendor/three/three.module.js" in app_specs, (
        "app.js should keep an explicit ./vendor/three/ local fallback import"
    )
    for spec in app_specs:
        assert not spec.lower().startswith(("http://", "https://", "//")), (
            f"app.js external import not allowed: {spec!r}"
        )
        target = _resolve_local_specifier(spec, DEMO_DIR, imports)
        assert target.is_file(), f"app.js import {spec!r} resolves to missing file {target}"
        assert target.is_relative_to(VENDOR_DIR.resolve()), (
            f"app.js import {spec!r} must stay inside vendor/: {target}"
        )


def test_vendored_threejs_transitive_import_closure_is_100_percent_local():
    html = INDEX_HTML.read_text(encoding="utf-8")
    imports = _parse_importmap(html)
    js_files = sorted(p for p in VENDOR_DIR.rglob("*.js") if p.is_file())
    assert len(js_files) == EXPECTED_FILE_COUNT - 1  # 6 JS modules

    # Graph reachable from the entry modules the page actually loads (plus
    # OrbitControls which is part of the vendored bundle).
    entries = [
        (VENDOR_DIR / "three" / "three.module.js").resolve(),
        (VENDOR_DIR / "three" / "addons" / "loaders" / "GLTFLoader.js").resolve(),
        (VENDOR_DIR / "three" / "addons" / "controls" / "OrbitControls.js").resolve(),
    ]
    visited: set[Path] = set()
    stack = list(entries)
    while stack:
        current = stack.pop()
        if current in visited:
            continue
        assert current.is_file(), f"missing vendored module in closure: {current}"
        assert current.is_relative_to(VENDOR_DIR.resolve()), f"module escapes vendor/: {current}"
        visited.add(current)
        source = current.read_text(encoding="utf-8")
        for spec in _extract_import_specifiers(source):
            assert not spec.lower().startswith(("http://", "https://", "//")), (
                f"{current.name} has external import: {spec!r}"
            )
            if spec == "three":
                target = (DEMO_DIR / imports["three"]).resolve()
            elif spec.startswith("three/addons/"):
                prefix = imports["three/addons/"]
                target = (DEMO_DIR / (prefix + spec[len("three/addons/") :])).resolve()
            elif spec.startswith("."):
                target = (current.parent / spec).resolve()
            else:
                raise AssertionError(f"{current.name} has unexpected bare import: {spec!r}")
            assert target.is_file(), f"{current.name} imports missing local file {spec!r} -> {target}"
            assert target.is_relative_to(VENDOR_DIR.resolve()), (
                f"{current.name} imports file outside vendor/: {target}"
            )
            stack.append(target)

    assert visited == {p.resolve() for p in js_files}, (
        f"vendored JS closure mismatch: unreferenced={sorted(p.name for p in (VENDOR_DIR.rglob('*.js')) if p.resolve() not in visited)}"
    )


# ---------------------------------------------------------------------------
# 2. Manifest hashes / bytes / MIT license
# ---------------------------------------------------------------------------
def test_vendor_manifest_hashes_bytes_and_mit_license(vendor_manifest: dict):
    manifest = vendor_manifest
    assert manifest["component"] == "three.js"
    assert manifest["package_name"] == "three"
    assert manifest["version"] == EXPECTED_VERSION
    assert manifest["revision"] == EXPECTED_REVISION
    assert manifest["spdx_license"] == "MIT"
    assert manifest["license_file"] == "LICENSE"
    assert manifest["path_base"] == "demos/phase2c_assembly/vendor/"

    upstream = manifest["upstream"]
    assert upstream["homepage"] == "https://threejs.org/"
    assert upstream["repository"] == "https://github.com/mrdoob/three.js"
    assert upstream["npm_package"] == f"https://www.npmjs.com/package/three/v/{EXPECTED_VERSION}"
    assert upstream["npm_tarball"] == f"https://registry.npmjs.org/three/-/three-{EXPECTED_VERSION}.tgz"
    assert re.fullmatch(r"[0-9a-f]{64}", upstream["npm_tarball_sha256"])
    assert isinstance(upstream["npm_tarball_bytes"], int) and upstream["npm_tarball_bytes"] > 0
    assert upstream["cdn_base_url"] == f"https://unpkg.com/three@{EXPECTED_VERSION}/"

    files = manifest["files"]
    assert isinstance(files, list) and len(files) == EXPECTED_FILE_COUNT
    paths = [entry["path"] for entry in files]
    assert len(paths) == len(set(paths)), "duplicate paths in VENDOR_MANIFEST.json"

    listed_js: set[str] = set()
    for entry in files:
        rel = entry["path"]
        assert isinstance(rel, str) and rel and not rel.startswith("/") and ".." not in Path(rel).parts
        path = VENDOR_DIR / rel
        assert path.is_file(), f"manifest lists missing file: {rel}"
        assert entry["spdx_license"] == "MIT", f"{rel}: SPDX license must be MIT"
        assert entry["bytes"] == path.stat().st_size, (
            f"{rel}: manifest bytes {entry['bytes']} != actual {path.stat().st_size}"
        )
        assert re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]), f"{rel}: bad sha256 format"
        actual_sha = _sha256(path)
        assert entry["sha256"] == actual_sha, (
            f"{rel}: manifest sha256 {entry['sha256']} != actual {actual_sha}"
        )
        assert entry["source_url"] == upstream["cdn_base_url"] + entry["upstream_path"]
        assert entry["source_url"].startswith("https://unpkg.com/")
        if rel.endswith(".js"):
            listed_js.add(rel)

    # Every .js file in vendor/ is accounted for by the manifest (no stray/unlisted JS).
    actual_js = {p.relative_to(VENDOR_DIR).as_posix() for p in VENDOR_DIR.rglob("*.js")}
    assert actual_js == listed_js, f"unlisted JS files in vendor/: {sorted(actual_js - listed_js)}"

    # License: verbatim upstream MIT text is kept in the tree and matches manifest.
    license_path = VENDOR_DIR / manifest["license_file"]
    assert license_path.is_file()
    license_text = license_path.read_text(encoding="utf-8")
    assert "The MIT License" in license_text
    assert "Copyright" in license_text and "three.js authors" in license_text
    assert "Permission is hereby granted, free of charge" in license_text
    assert 'THE SOFTWARE IS PROVIDED "AS IS"' in license_text
    assert "WITHOUT WARRANTY OF ANY KIND" in license_text
    license_entry = next(e for e in files if e["path"] == manifest["license_file"])
    assert license_entry["bytes"] == license_path.stat().st_size
    assert license_entry["sha256"] == _sha256(license_path)

    # Core bundle sanity: SPDX header + exact REVISION string.
    core = (VENDOR_DIR / "three" / "three.core.js").read_text(encoding="utf-8")
    module = (VENDOR_DIR / "three" / "three.module.js").read_text(encoding="utf-8")
    assert "SPDX-License-Identifier: MIT" in core
    assert "SPDX-License-Identifier: MIT" in module
    assert f"const REVISION = '{EXPECTED_REVISION}';" in core
    assert "from './three.core.js'" in module


# ---------------------------------------------------------------------------
# 3. THIRD_PARTY_NOTICES + README documentation
# ---------------------------------------------------------------------------
def test_third_party_notices_and_readme_register_vendored_threejs(vendor_manifest: dict):
    notices = NOTICES.read_text(encoding="utf-8")
    assert "three.js" in notices
    assert EXPECTED_VERSION in notices
    assert "MIT" in notices
    assert "https://github.com/mrdoob/three.js" in notices
    assert vendor_manifest["upstream"]["npm_tarball"] in notices
    assert vendor_manifest["upstream"]["npm_tarball_sha256"] in notices
    for entry in vendor_manifest["files"]:
        assert entry["path"] in notices, f"THIRD_PARTY_NOTICES.md missing vendored path {entry['path']}"
        assert entry["sha256"] in notices, f"THIRD_PARTY_NOTICES.md missing sha256 for {entry['path']}"

    readme = README.read_text(encoding="utf-8")
    assert EXPECTED_VERSION in readme
    assert "VENDOR_MANIFEST.json" in readme
    assert "127.0.0.1" in readme
    assert "断网" in readme and "离线" in readme
    assert "vendor/three" in readme


# ---------------------------------------------------------------------------
# 4. Zero mesh.name regression + node --check app.js
# ---------------------------------------------------------------------------
def test_zero_mesh_name_regression_and_node_name_contract():
    src = APP_JS.read_text(encoding="utf-8")
    assert re.search(r"mesh\s*\.\s*name", src) is None, (
        "app.js must never reference mesh.name (TShape reuse overwrites mesh names)"
    )
    assert re.search(r"getObjectByName\(\s*spec\.name\s*\)", src), (
        "app.js must bind nodes via getObjectByName(spec.name)"
    )
    assert "node.name" in src
    assert "bind_by !== 'node.name'" in src or "bind_by === 'node.name'" in src or "bind_by" in src


def test_node_check_app_js_exits_zero():
    node = _find_node()
    if node is None:
        pytest.skip("node binary not available; node --check app.js skipped")
    proc = subprocess.run(
        [str(node), "--check", str(APP_JS)],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=60,
    )
    assert proc.returncode == 0, f"node --check app.js failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


# ---------------------------------------------------------------------------
# 5. Node 22 offline ES-module import + real GLTFLoader parses demo.glb
# ---------------------------------------------------------------------------
def test_vendored_threejs_imports_and_parses_demo_glb_in_node_offline():
    node = _find_node()
    if node is None:
        pytest.skip("node binary not available; vendored ES module import smoke skipped")
    major = _node_major(node)
    if major is not None and major < 20:
        pytest.skip(f"node {major} is too old: module.register requires Node >= 20")

    three_url = (VENDOR_DIR / "three" / "three.module.js").resolve().as_uri()
    gltf_url = (VENDOR_DIR / "three" / "addons" / "loaders" / "GLTFLoader.js").resolve().as_uri()
    orbit_url = (VENDOR_DIR / "three" / "addons" / "controls" / "OrbitControls.js").resolve().as_uri()
    bgu_url = (VENDOR_DIR / "three" / "addons" / "utils" / "BufferGeometryUtils.js").resolve().as_uri()
    sk_url = (VENDOR_DIR / "three" / "addons" / "utils" / "SkeletonUtils.js").resolve().as_uri()
    glb_path = str(GLB.resolve())

    script = f"""
import module from 'node:module';
import fs from 'node:fs';

const threeUrl = {json.dumps(three_url)};
const hooks = `export async function resolve(specifier, context, nextResolve) {{
  if (specifier === 'three') return {{ url: ${{JSON.stringify(threeUrl)}}, shortCircuit: true }};
  return nextResolve(specifier, context);
}}`;
module.register('data:text/javascript,' + encodeURIComponent(hooks));

const THREE = await import(threeUrl);
if (THREE.REVISION !== {json.dumps(EXPECTED_REVISION)}) {{
  throw new Error('unexpected three.js REVISION: ' + THREE.REVISION);
}}
if (typeof THREE.Scene !== 'function' || typeof THREE.WebGLRenderer !== 'function') {{
  throw new Error('core three.js exports missing');
}}

const {{ GLTFLoader }} = await import({json.dumps(gltf_url)});
const {{ OrbitControls }} = await import({json.dumps(orbit_url)});
const BGU = await import({json.dumps(bgu_url)});
const SK = await import({json.dumps(sk_url)});
if (typeof GLTFLoader !== 'function') throw new Error('GLTFLoader export missing');
if (typeof OrbitControls !== 'function') throw new Error('OrbitControls export missing');
if (typeof BGU.toTrianglesDrawMode !== 'function') throw new Error('BufferGeometryUtils export missing');
if (typeof SK.clone !== 'function') throw new Error('SkeletonUtils clone export missing');

const buf = fs.readFileSync({json.dumps(glb_path)});
const ab = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
const loader = new GLTFLoader();
const gltf = await new Promise((resolve, reject) => loader.parse(ab, '', resolve, reject));
if (gltf.animations.length !== 0) throw new Error('expected static GLB animations=0');
const expectedNodes = ['base', 'arm_a', 'arm_b', 'slider_a'];
for (const name of expectedNodes) {{
  if (!gltf.scene.getObjectByName(name)) throw new Error('missing node.name ' + name);
}}
console.log(
  'VENDOR_NODE_SMOKE_OK revision=' + THREE.REVISION +
  ' nodes=' + expectedNodes.length +
  ' animations=' + gltf.animations.length
);
"""
    proc = subprocess.run(
        [str(node), "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=120,
    )
    assert proc.returncode == 0, (
        f"vendored ES module import / GLB parse failed (exit {proc.returncode})\n"
        f"--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
    )
    assert "VENDOR_NODE_SMOKE_OK revision=188 nodes=4 animations=0" in proc.stdout


# ---------------------------------------------------------------------------
# 6. Local http.server bound ONLY to 127.0.0.1 serves all routes HTTP 200
# ---------------------------------------------------------------------------
def _listening_ipv4_addresses(port: int) -> list[str]:
    """/proc/net/tcp listening IPv4 addresses (hex, e.g. 0100007F = 127.0.0.1)."""
    proc_tcp = Path("/proc/net/tcp")
    if not proc_tcp.is_file():
        return []
    out: list[str] = []
    for line in proc_tcp.read_text(encoding="utf-8").splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        local, state = parts[1], parts[3]
        if state.upper() != "0A":  # TCP_LISTEN
            continue
        ip_hex, port_hex = local.split(":")
        if int(port_hex, 16) == port:
            out.append(ip_hex.upper())
    return out


def test_local_http_server_bound_127_0_0_1_serves_all_js_and_glb_200():
    # Pick a free loopback port, then launch http.server explicitly bound to 127.0.0.1.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    cmd = [
        sys.executable,
        "-u",
        "-m",
        "http.server",
        str(port),
        "--bind",
        "127.0.0.1",
        "--directory",
        str(DEMO_DIR),
    ]
    assert cmd[cmd.index("--bind") + 1] == "127.0.0.1"
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    # Never route loopback through any ambient HTTP proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{port}"

    try:
        # Wait until the server answers / with 200.
        body = None
        deadline = time.time() + 10.0
        while time.time() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                pytest.fail(
                    f"http.server exited early (rc={proc.returncode})\nstdout={out}\nstderr={err}"
                )
            try:
                with opener.open(base + "/", timeout=1.0) as resp:
                    if resp.status == 200:
                        body = resp.read()
                        break
            except Exception:
                time.sleep(0.1)
        assert body is not None, "http.server did not become ready within 10s"
        assert b'<canvas id="viewport"' in body, "GET / did not return index.html"

        # Confirm loopback-only bind. On Linux /proc/net/tcp is authoritative:
        # 0100007F == 127.0.0.1; 00000000 would mean 0.0.0.0 (all interfaces).
        if Path("/proc/net/tcp").is_file():
            addrs = _listening_ipv4_addresses(port)
            assert addrs, f"port {port} not found in /proc/net/tcp listening sockets"
            assert all(a == "0100007F" for a in addrs), (
                f"http.server must bind only 127.0.0.1 (0100007F), got {addrs}"
            )

        # Every file the demo needs (all .js / .glb plus HTML/JSON/LICENSE) must be 200.
        all_files = sorted(p for p in DEMO_DIR.rglob("*") if p.is_file())
        js_and_glb = {p for p in all_files if p.suffix in (".js", ".glb")}
        assert js_and_glb, "demo must contain .js and .glb files"
        assert GLB in js_and_glb, "demo.glb must be present"
        assert len(list(VENDOR_DIR.rglob("*.js"))) == EXPECTED_FILE_COUNT - 1

        for local_path in all_files:
            rel = local_path.relative_to(DEMO_DIR).as_posix()
            url = base + "/" + urllib.parse.quote(rel)
            with opener.open(url, timeout=5.0) as resp:
                assert resp.status == 200, f"GET {url} -> HTTP {resp.status}"
                data = resp.read()
                assert len(data) == local_path.stat().st_size, (
                    f"GET {url}: body {len(data)} B != local {local_path.stat().st_size} B"
                )
                content_length = resp.headers.get("Content-Length")
                if content_length is not None:
                    assert int(content_length) == local_path.stat().st_size, (
                        f"GET {url}: Content-Length {content_length} != local size"
                    )

        # Spot-check GLB magic + vendored module served from local vendor path.
        with opener.open(base + "/demo.glb", timeout=5.0) as resp:
            assert resp.read(4) == b"glTF"
        with opener.open(base + "/vendor/three/three.module.js", timeout=5.0) as resp:
            text = resp.read().decode("utf-8", "replace")
            assert "SPDX-License-Identifier: MIT" in text[:200]
            assert "from './three.core.js'" in text[:8000]
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
