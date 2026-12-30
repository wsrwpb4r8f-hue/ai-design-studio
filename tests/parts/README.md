# tests/parts — deterministic public 10-part regression fixtures (NOT an LLM benchmark)

The ten parts here (P01–P10, aligned with `docs/ROADMAP.md` §3.1) are
**hand-written** `PartSpec v1.0` JSON files plus hand-written `build123d 0.15.0`
scripts used to regression-test the Phase 1 deterministic pipeline:

```
PartSpec (schema + S1–S12) -> sandbox -> build123d -> STEP/STL
  -> B-rep re-read measurement -> hardcoded C1–C5 gates (≤0.01 mm)
  -> parameter edit written back into PartSpec -> 0-LLM recompute
```

> **They are NOT benchmark scores.** All scripts are hand-written; no LLM is
> called. They do not measure first-pass or post-repair rates. The public
> 10-part real-LLM benchmark (`eval/run_benchmark.py --suite public`, prompts
> in `prompts.json`) and the private held-out set
> (`eval/run_benchmark.py --suite heldout --heldout-dir <private>`) are
> separate. Parameter edits are scored separately from the two rates
> (`param_edits.json`, 20 deterministic groups, 0 LLM calls).

| File | Notes |
|---|---|
| `P01.json` / `scripts/P01.py` | identical to `docs/schema/examples/mounting_plate.v1.json`; 100×60×8, 4×Ø6 corners inset 10, R5 corner fillets |
| `P02.json` / `scripts/P02.py` | 80×50×60 L-bracket; 2×Ø5 through base (z axis) + 2×Ø5 through vertical plate (y axis) |
| `P03.json` / `scripts/P03.py` | Ø120×12 flange; Ø40 bore + 6×Ø10 on PCD 90 starting 0° |
| `P04.json` / `scripts/P04.py` | 120×80×40 open-top enclosure, declared wall 3 mm (C5 hard gate), 4×Ø4 bottom holes inset 10 |
| `P05.json` / `scripts/P05.py` | stepped shaft along X, total 100: Ø20×60 middle + 2×Ø12×20 ends; C2 sanity volume (analytic N/A) |
| `P06.json` / `scripts/P06.py` | Ø80×10 disk; Ø20 bore + 4×Ø8 on PCD 60 at 0°/90°/180°/270° |
| `P07.json` / `scripts/P07.py` | flanged bushing: Ø30 body, total 40, Ø45×6 flange, Ø18 through bore; C2 sanity volume |
| `P08.json` / `scripts/P08.py` | 80×40×20 bridge block, centered 20×20 square through slot, 4×Ø6 holes |
| `P09.json` / `scripts/P09.py` | 60×60×5 heat-sink base + 5 fins 60×2×20 (pitch 12: outermost fin faces 5 mm from base edge); C2 analytic volume 30,000 mm³ |
| `P10.json` / `scripts/P10.py` | 100×50×10 plate, 2×Ø6.6 through holes + Ø11×4 counterbores on top face |

Supporting files:

- `prompts.json` — public prompt texts (`m5-v1`), the only input given to the
  LLM by the benchmark runner. Prompt version and SHA-256 hashes are recorded
  in every run result.
- `param_edits.json` — 2 valid parameter-edit groups per part (20 total).
- `tests/heldout/` — **rules + empty SHA-256 manifest only**; no held-out
  prompts, specs, answers or numbering details live in this repository.

### PartSpec v1.0 representation notes

`PartSpec v1.0` has no dedicated stepped-shaft, flange, shell or fin features.
For P04/P05/P07/P09 the scripts build the exact geometry deterministically and
the `features` section records the envelope/semantic parameters the C1–C5
assertions compare against (`A2` in each spec states the convention):

- P04 `enclosure`: `box` + `through_hole`; hollow cut is done by the script
  (wall thickness is declared as `wall_thickness` → C5 exact gate).
- P05 `shaft`: `F1 cylinder` (axis `x`, overall length × middle diameter) and
  `F2 cylinder` (end diameter); end-segment length = `(total_length − middle_length)/2`.
- P07 `bushing`: `F1 tube` (body OD / bore / total length) + `F2 cylinder`
  (flange OD × flange thickness).
- P09 `heat_sink`: `box` base + `box_array` (linear array along `y`, centered,
  count 5). Note: the prompt says the outermost fin faces leave 5 mm from the
  base edge; with 5 fins of width 2 that gives pitch 12 (centers y =
  −24, −12, 0, 12, 24), which is what `fin_pitch = 12` encodes (the parenthetical
  center list in `ROADMAP.md` §3.1 was an arithmetic slip; acceptance metrics —
  bbox 60/60/25, volume 30,000 mm³ — are identical either way).
