# tests/heldout — held-out isolation rules (NO held-out content here)

This directory contains **only rules and an empty SHA-256 manifest template**.
It deliberately contains **no held-out prompts, no PartSpecs, no scripts, no
expected answers, no part numbering details and no scores** (docs/ROADMAP.md §3.5).

## Isolation rules

1. **Private location only.** The held-out 10 parts (prompts + reference
   `PartSpec`s + hand-written reference scripts + optional `param_edits.json`)
   live in a private directory **outside this repository**, held by the reviewer
   or evaluator. Nothing from that directory may be copied into
   `ai-design-studio/`, `tests/parts/`, git history, CI logs, examples, prompts
   or chat logs during development.
2. **Public repo holds only the SHA-256 manifest + the runner.**
   `tests/heldout/manifest.sha256` lists one line per private file:
   `<64-hex sha256>  <relative-path-under-heldout-dir>`.
   The file is populated by the reviewer **after** freezing the private set and
   before the one-shot evaluation run. An empty manifest is rejected by
   `eval/run_benchmark.py` (it never guesses or fabricates entries).
3. **Private directory layout** (same shape as `tests/parts/`):
   - `prompts.json` — `{"prompt_version": "...", "prompts": {"<PART_ID>": "..."}}`
   - `<PART_ID>.json` — reference `PartSpec v1.0` (answers clarification fixtures + param edits)
   - `scripts/<PART_ID>.py` — hand-written reference script (not shown to the LLM)
   - `param_edits.json` — optional deterministic parameter-edit groups
   Every one of these files must be listed in the manifest; the runner refuses
   to load any part file that is not covered by a verified manifest entry.
4. **Read-only for the runner, forbidden for development.** Only
   `eval/run_benchmark.py --suite heldout --heldout-dir <private>` reads the
   private directory — and only after verifying every SHA-256 digest. Developers
   must not open it while tuning the public set (M0–M4 and public-set tuning).
5. **Freeze then run once.** Freeze prompt templates (record version + hashes),
   assertion rules, examples, model name/version and `temperature=0.0`, record
   the commit, then run the held-out set **once** — one round per part, no
   best-of-N. Freezing happens before the run; nothing is changed afterwards to
   "fix" held-out results.
6. **Same harness, separate table.** The runner uses the exact same flow as the
   public suite (prompt only; clarification answers taken from the private
   reference PartSpec; real LLM only — `mock` is refused). Results are reported
   as raw counts (`first_pass = x/10`, `post_repair = y/10`, qualification
   `>=8/10` and `>=9/10`) in a separate "未公开集" section using redacted ids
   (e.g. H01–H10) without prompt details; FAIL entries keep their original
   errors. A gap >20 percentage points vs the public suite must be flagged as
   "过拟合风险".
7. **Rotation.** After one round's results are published, rotate in a fresh
   held-out set; the old set may then be made public. If the held-out set was
   seen during public tuning, that run is void and a new set must be used.

See `docs/ROADMAP.md` §3.5 and `eval/run_benchmark.py`.
