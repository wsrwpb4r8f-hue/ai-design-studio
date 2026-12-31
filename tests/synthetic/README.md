# tests/synthetic — 3 synthetic composite fixtures (S1–S3)

These three parts are **synthetic composite fixtures** for the Wave 1 Track 1
work (validator axis-awareness + clarification consistency). They are **NOT**
part of the public 10-part denominator (`tests/parts/`, 22 files / root hash
`feccdcab…a991`) and **NOT** an LLM benchmark score. No LLM is called: every
spec/script below is hand-written and the tests assert the deterministic
pipeline (`PartSpec -> sandbox -> build123d 0.15.0 -> STEP/STL -> B-rep
re-read -> C1–C5 hard gates <= 0.01 mm`, 0 LLM calls).

| File | Geometry | Purpose |
|---|---|---|
| `S1.json` / `scripts/S1.py` | 带凸台安装座: base 80×60×8 + centered boss 40×30×15 (total 23); central Ø12 through bore (boss + base); 4×Ø6 corner holes inset 10; bbox `[80,60,23]` | Multi-`box` envelope (stacked Z), bore through boss+base, 5 holes |
| `S2.json` / `scripts/S2.py` | 阶梯法兰盘: Ø90×10 base + coaxial Ø60×12 boss (total 22); central Ø24 bore; 6×Ø7 bolt holes on PCD 72 starting 0°; bbox `[90,90,22]`, 7 holes | Coaxial stacked `tube` envelope, polar bolt circle, 7 holes |
| `S3.json` / `scripts/S3.py` | 沉孔+侧孔连接块: 60×40×12 block; 2×Ø5 through holes at (12,20)/(48,20) with Ø9×3 top counterbores; 1×Ø4 through hole **along Y** at x=30, z=8 | Directly exercises the axis-aware analytic volume (Y-axis hole cut length = width 40, not height 12) and axis-aware `explicit_xy` bounds ((x,z) plane for axis=y) |

Supporting files:

- `param_edits.json` — 2 deterministic parameter-edit groups per part (6 total).
- `test_synthetic.py` — pytest suite: spec validation, 3/3 raw count, C1–C5
  hard gates, hole/bbox facts, exact analytical volume error < 0.5 % (C2
  tolerance), and the 6 parameter-edit recomputes (0 LLM calls).

These fixtures are analogous to `tests/parts/` in spirit (deterministic
regression, not benchmark numbers) but live in their own directory so the
public 10-part fixture set and its hash manifest stay untouched.
