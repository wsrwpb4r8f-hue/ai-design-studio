# AI Design Studio

**Open-source, local-first AI CAD studio: describe a part in words → answer a few dimension questions → get an editable parametric model (build123d) → self-check → 3D preview → tweak parameters → export STEP / STL.**

> **Status: Phase 1 M0 + M1 implemented on local branch `feat/phase1-m0-m1` (145 pytest green) — PartSpec v1.0 structural + semantic validation, ApprovalGate, Build123dAdapter with B-rep STEP re-read measurement, hardcoded C1–C5 self-check (C5-approx warning only), Linux sandbox backend, dual-brain LLM contract layer, and 0-LLM parameter-edit recompute over 3 hand-written reference parts (P01–P03, deterministic pipeline regression — NOT an LLM benchmark).**
> Windows AppContainer/Job Object is a skeleton pending CI Windows runner; M2–M5 (agent state machine, web UI, public 10-part LLM benchmark) are next. `main` stays at the Phase 0 baseline; nothing has been pushed to GitHub. See `docs/PROGRESS.md`.

[简体中文 README](./README.zh-CN.md)

---

## Why this project

Commercial AI-CAD products (Zoo Design Studio / Zookeeper, Adam / CADAM, Fusion Assistant, Onshape, Siemens Designcenter Copilot) show the direction, but they are closed, subscription-based, or — in the case of the open-source options — based on OpenSCAD (no STEP export) or GPL-licensed code we cannot reuse under a permissive license.

This project takes a deliberately narrow first step:

- **Code-as-CAD**: every model is a readable, versionable `build123d` Python script plus a parameter table (`PARAMS`).
- **Truth comes from geometry, not from the LLM**: dimensions are measured back from the exported STEP (OCCT B-rep) and compared to nominal values with a **0.01 mm** tolerance.
- **PartSpec v1.0 dual validation**: formal JSON Schema (Draft 2020-12) + semantic validation layer (uniqueness, referential integrity, geometric constraints, unconfirmed-`critical` blocking).
- **AI-written code only runs in a sandbox**: subprocess + `resource` limits (CPU / memory / file size / process count), wall-clock kill of the process group, Python audit hooks (no sockets, no writes outside the temp workdir), output validation.
- **Phase 1 is a single agent** doing one closed loop; multi-agent orchestration (10 roles) is documented as a Phase 3+ evolution only. Image input and animation are Phase 2+.
- **Apache-2.0** throughout, with a clean license boundary (no GPL/AGPL code, no non-commercial model weights bundled).

---

## What is in this repository (Phase 0 deliverables)

| File | Contents |
|---|---|
| [`docs/RESEARCH.md`](./docs/RESEARCH.md) | Market & GitHub research (with a dedicated deep-dive on the 6 required repositories: `earthtojake/text-to-cad`, `Adam-CAD/CADAM`, `pzfreo/build123d-mcp`, `jdilla1277/agentcad`, `NejcDvorsek/sw-mcp`, `pakupaku5260/cad-mcp`), license red lines, commercial product comparison, mesh→CAD reality check (A/B/C model tiers), cost & MVP boundary, references, unverified items |
| [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) | System architecture, unified `CADEngineAdapter` interface, Phase 1 single-agent state machine, 10-role multi-agent design (Phase 3+), sandbox design (Linux vs Windows), Local Agent (Windows connector) security boundary, final tech-stack choice, directory plan |
| [`docs/ROADMAP.md`](./docs/ROADMAP.md) | Phase 1–5 roadmap; Phase 1 milestones M0–M5, the **10 fixed test parts**, and acceptance criteria A1–A5 |
| [`docs/PROGRESS.md`](./docs/PROGRESS.md) | Living progress log (**read this first before any work**): Done / Not done / Known issues / Next |
| [`docs/EVIDENCE.md`](./docs/EVIDENCE.md) | Raw sandbox probe records (environment, build123d STEP/STL test, sandbox limits test, FreeCAD probe), GitHub metadata snapshot, license excerpts |
| [`docs/schema/part_spec.v1.schema.json`](./docs/schema/part_spec.v1.schema.json) | **Formal `PartSpec v1.0` JSON Schema** (Draft 2020-12; `additionalProperties: false` at every level; per-parameter `unit: mm | deg`; separate `constraints`; fully structured `features`/`positions`; `source`/`confirmed`/`criticality` gate) |
| [`docs/schema/examples/mounting_plate.v1.json`](./docs/schema/examples/mounting_plate.v1.json) · [`docs/schema/validate.py`](./docs/schema/validate.py) | Valid positive example; structural + semantic validation script (with positive/negative self-tests) |
| `LICENSE` | Apache License 2.0 |
| `.env.example` | Configuration template (LLM provider, server, sandbox limits) |

---

## Key verified facts (2026-12-30)

- **CAD engine selected: `build123d 0.15.0` + `nanocct 8.0.2.2` (Open CASCADE Technology 8 bindings, Apache-2.0; OCCT itself is LGPL-2.1 with the Open CASCADE exception).**
  Verified in this sandbox (Python 3.12.16, 4 cores, 4 GB RAM): built a 60×40×12 mm plate with a Ø16 through hole, R4 fillets and a 20×10×6 pad with a Ø6 hole → **1 solid, volume 27,252.8 mm³** → `export_step` 0.08 s (**62,572 bytes**, `ISO-10303-21;` header) → `export_stl` 0.01 s (**40,184 bytes**, trimesh: 802 faces, watertight, volume 27,255.35) → STEP re-import volume 27,252.80. Total 3.81 s. See `docs/EVIDENCE.md` §3.
- **Sandbox limits verified**: `RLIMIT_AS` → `MemoryError`; `RLIMIT_CPU` → SIGXCPU in 2.0 s; wall timeout kill; `RLIMIT_FSIZE` → `Errno 27`; **rlimit alone does not block network** (connection to 1.1.1.1:80 succeeded) — a Python `sys.addaudithook` blocked sockets and out-of-workdir writes while build123d still exported STEP/STL in 5.0 s. This sandbox has no `unshare` / Docker / bwrap / libseccomp (see §4 of EVIDENCE).
- **FreeCAD headless STEP validation is blocked in this sandbox** (AppImage 767 MB > 512 MiB per-file hard limit; micromamba install of conda-forge `freecad 26.3` crashed in the transaction phase; no apt/root). It is marked **pending real-machine/CI verification** in `docs/PROGRESS.md` and `docs/ROADMAP.md` §3.4.
- **License red lines**: OpenSCAD (GPL-2.0), Blender (GPL), LibreDWG (GPL-3.0), CADAM (GPL-3.0), blender-mcp (GPL-3.0) cannot be linked into this Apache-2.0 project; DWG requires ODA membership (from $3,000/yr) or GPL LibreDWG → **DXF only** in this project; Hunyuan3D (territory excludes EU/UK/South Korea), SAM 3D (custom SAM License), CAD-Recode (CC-BY-NC-4.0 weights), Text2CAD (CC BY-NC-SA 4.0) → **no 3D generation weights bundled**; only MIT/Apache-2.0 weights (TripoSR, TRELLIS, InstantMesh) may be considered as optional Phase 2 plugins.

---

## Phase 1 MVP (planned, not yet implemented)

One closed loop, one agent:

```
text description → clarification questions (≤3) → PartSpec JSON
→ build123d script (LLM) → sandboxed execution → geometry self-check (0.01 mm)
→ 3D preview (three.js) → parameter edit (deterministic, no LLM) → export STEP / STL
```

Acceptance criteria (finalized, tracked in `docs/ROADMAP.md` §3 and `docs/PROGRESS.md`):

1. **Public 10 fixed test parts: first-pass ≥8/10, post-repair (≤3 repairs) ≥9/10**; **held-out 10 parts on the same bar**; reports must give **raw counts** (e.g. `8/10`), with fixed model/temperature/prompt version and **one scored run per part** (no cherry-picking);
2. **declared dimensions vs measured geometry error ≤ 0.01 mm**;
3. **STEP files reconcile in FreeCAD on all three checks** (bounding box ≤0.01 mm, volume ≤0.1%, solid count strictly equal — pending real-environment verification, blocked in the research sandbox);
4. **a new user can install and run following this README**;
5. **parametric edit test scored separately**: 0 LLM calls, deterministic recompute, self-check still passes;
6. **the real pass rate is reported** — never hard-coded.

---

## Working agreement

- **Read [`docs/PROGRESS.md`](./docs/PROGRESS.md) before starting any work**, and update it (Done / Not done / Known issues / Next) before finishing.
- The Phase 0 second-round review is closed (`PartSpec v1.0` schema + semantic layer + finalized pass bars/anti-gaming/held-out rotation + spike hardening landed); Phase 1 M0/M1 starts after reporting to the owner.
- Do not push to GitHub from autonomous tasks; keep the repository local until the owner decides. Installing software, spending money, deleting files and publishing to GitHub all require explicit owner approval.
- Keep the license boundary: no GPL/AGPL code, no non-commercial model weights, no DWG.

---

## License

[Apache-2.0](./LICENSE) © 2026 AI Design Studio contributors.

Third-party note: once implementation starts, the project will dynamically link against Open CASCADE Technology (LGPL-2.1 with the Open CASCADE exception) via the `nanocct` / `OCP` wheels, and will include the required notices in `THIRD_PARTY_NOTICES.md`.
