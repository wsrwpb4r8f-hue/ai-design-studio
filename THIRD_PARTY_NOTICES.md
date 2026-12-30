# Third-Party Notices & Provenance Ledger

AI Design Studio is licensed under **Apache-2.0** (see `LICENSE`).
This file records (1) runtime dependencies and their licenses and (2) the
**provenance ledger** for design contracts / geometric algorithm ideas we
borrowed from other open-source projects, as required by the Phase 0 review
(神里绫华, Pachat「跑」群 `#69`).

> **Porting statement (移植出处台账声明)**
> For `jdilla1277/agentcad`, `pzfreo/build123d-mcp` and `earthtojake/text-to-cad`:
> **no source code was copied** into this repository in Phase 1 M0/M1. Only
> *design contracts* (workflow stages, JSON contracts, sandbox layering) and
> *geometric algorithm ideas* (cylindrical-face enumeration, hole/boss
> classification by normal·radial sign, half-cylinder face merging) were
> re-implemented from scratch against `build123d 0.15` + `nanocct 8`. If a
> future change ports any literal code or substantial portion from these
> projects, it MUST keep the original copyright header and license notice at
> the ported source and be added to the table below.

---

## 1. Inspirations / provenance ledger (设计契约与算法思路借鉴)

| Source repo | License | Borrowed scope (借鉴范围) | What we changed / did NOT copy (我们的改动与边界) |
|---|---|---|---|
| [`jdilla1277/agentcad`](https://github.com/jdilla1277/agentcad) | **Apache-2.0** | Workflow contract `Inspect → Specify → Build → Validate → Deliver`; the idea of a versioned `spec.json` + `check-spec` gate; versioned artifact directories; local three.js viewer concept. | Re-implemented as `ais/pipeline/parametric.py`, `ais/spec/` (our own PartSpec v1.0 schema, not agentcad's `spec.json`) and `ais/storage/project_store.py`. No agentcad code was copied; agentcad targets `build123d 0.10–0.11`, we target `0.15.0` + `nanocct 8.0.2.2`. |
| [`pzfreo/build123d-mcp`](https://github.com/pzfreo/build123d-mcp) | **Apache-2.0** | Tool split (`execute` / `measure` / `export`); idea of cylindrical-face hole / boss / counterbore recognition; three-layer Python-level sandbox (import whitelist + restricted builtins + AST dunder ban). | Re-implemented in `ais/engines/build123d_adapter.py` (B-rep re-read measurement, canonical cylinder merging of OCCT-split half faces) and `ais/sandbox/` (added OS-level `subprocess + rlimit + start_new_session + wall-clock kill` on top; build123d-mcp's Python-level sandbox alone is explicitly judged insufficient in `docs/RESEARCH.md` §2.4). No code copied. |
| [`earthtojake/text-to-cad`](https://github.com/earthtojake/text-to-cad) | **MIT** | Code-as-CAD idea (part = readable build123d script + parameter table), strict post-export verification checklist (self-check before delivery), export STEP/STL pipeline. | Re-implemented `ais/checks/assertions.py` C1–C5 for our PartSpec v1.0 + `nanocct 8`; not dependent on its `cad` CLI/skills (`build123d<0.14`). No code copied. |

**Attribution note (if code is ported later):** the upstream Apache-2.0 and MIT
licenses both require retaining the original copyright and license text in
ported files. The ledger rows above must then be extended with the exact source
file path, commit SHA, and the ported block.

---

## 2. Runtime dependencies (installed via PyPI / wheel, not vendored)

| Component | Version (verified in this sandbox) | License | Notes |
|---|---|---|---|
| Open CASCADE Technology (OCCT) | 8.x via `nanocct 8.0.2.2` | **LGPL-2.1 with Open CASCADE Exception** | Dynamically linked through the `nanocct` Python wheel; not statically embedded in our source. LGPL notice retained here. The Open CASCADE Exception permits use in Apache-2.0 code. |
| `nanocct` | 8.0.2.2 | **LGPL-2.1 + exception** (Python bindings of OCCT) | Ships OCCT binaries; used as a normal wheel dependency. |
| `build123d` | 0.15.0 | **Apache-2.0** | CAD DSL over OCCT used to author parts and to re-read STEP for measurement. |
| `trimesh` | 5.2.6 | **MIT** | STL watertight / winding consistency / volume validation, surface sampling for C5 approximate wall thickness (ray/triangle test implemented in pure NumPy in `ais/checks/wall_thickness.py` because `rtree` is not installed). |
| `numpy` | 2.6.0 | **BSD-3-Clause** | Array math for sampling / ray-triangle intersections. |
| `scipy` | 1.18.1 | **BSD-3-Clause** | Pulled in by build123d dependency closure. |
| `ezdxf` | 1.4.5 | **MIT** | DXF read/write (optional export in M4; already installed with build123d). |
| `fastapi` / `uvicorn` / `pydantic` | 0.170.3 / 0.58.0 / 2.14.4 | **MIT / BSD-3-Clause / MIT** | Local web API (M4) and data schemas. |
| `pytest` | 9.2.0 | **MIT** | Test runner (dev dependency). |
| `PyYAML` | 6.0.5 | **MIT** | YAML parsing for the CI workflow structure tests (dev dependency; not GPL/AGPL). |
| `httpx2` | 2.18.4 | **BSD-3-Clause AND MIT** | HTTP client required by `starlette.testclient` for FastAPI `TestClient` tests (dev dependency; not GPL/AGPL). |

**Not bundled / not used as code:** GPL-3.0 projects (`Adam-CAD/CADAM`,
`OpenSCAD`, `Blender`, `LibreDWG`), any non-commercial 3D-generation weights
(`Hunyuan3D`, `SAM 3D`, `CAD-Recode`, `Text2CAD`). FreeCAD is used in Phase 1
only as an external independent process for A3 reconciliation (not a library
dependency; not installed in the M1 sandbox).

### 2.2 M5-prep CI pins & external tools (no new library dependencies)

- **No new runtime dependencies** were added in M5-prep (`feat/phase1-m5-prep-10parts`):
  `pyproject.toml` still lists only `build123d==0.15.*`, `nanocct==8.0.*`,
  `trimesh`, `numpy`, `fastapi`, `uvicorn`, `pydantic` as runtime dependencies
  (+ dev `pytest`, `PyYAML`, `httpx2`; the two test-only dev extras were added so
  CI `pytest` collects `tests/unit/test_ci_and_scripts.py` (yaml) and
  `tests/unit/test_server_api.py` (httpx2 via starlette.testclient)).
- **FreeCAD 26.3** (LGPL-2.1) is used in the `freecad-a3` CI job **only** as an
  external independent process for STEP A3 reconciliation, never linked into
  our code: official GitHub release AppImage
  `FreeCAD_26.3-Linux-x86_64.AppImage`
  (`https://github.com/FreeCAD/FreeCAD/releases/download/26.3/FreeCAD_26.3-Linux-x86_64.AppImage`,
  SHA-256 `e2028091b1e4168ce75f62f49e9a6694932f7865911a712efed1368ee96c39b2`),
  cached with `actions/cache@v4` and extracted without FUSE via
  `--appimage-extract` (`QT_QPA_PLATFORM=offscreen`).
- `docker/Dockerfile.sandbox`, `scripts/spike_windows_appcontainer.py`,
  `scripts/license_scan.py`, `scripts/freecad_open_check.FCMacro`,
  `scripts/freecad_a3_check.py`, `eval/run_benchmark.py`, `eval/param_edits.py`
  and `.github/workflows/ci.yml` are original code for this repository
  (Apache-2.0). No third-party code or JS was vendored.
- `scripts/license_scan.py` verifies this ledger against `pyproject.toml` +
  installed distribution metadata: **zero GPL/AGPL strong copyleft** in the main
  dependency closure; weak copyleft (LGPL-2.1 OCCT/nanocct) accepted only with
  the Open CASCADE Exception already recorded above.

### 2.1 Web frontend (Phase 1 M4) — original code, no third-party JS bundled

- `ais/web/index.html`, `styles.css`, `app.js`, `viewer.js` are **original code**
  written for this repository (Apache-2.0). No minified library, no CDN script,
  no external font is loaded; the STL 3D preview is a native WebGL renderer with
  a Canvas 2D fallback written in `viewer.js`.
- **three.js is NOT vendored** in this commit. `ais/web/vendor/README.md` only
  documents the optional hook (`window.AIS_USE_THREE_RENDERER`): if three.js
  (MIT) is later downloaded with user approval and placed under
  `ais/web/vendor/`, its MIT copyright/license text must be added to the table
  above at that time.
- The frontend is served locally by `ais/server.py` (FastAPI `StaticFiles`) on
  `127.0.0.1` only by default.

---

## 3. Data / docs

- `docs/RESEARCH.md` contains public GitHub metadata (stars, license, push dates)
  as of 2026-12-30; it is factual research, not copied source code.
