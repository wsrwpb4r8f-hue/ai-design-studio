#!/usr/bin/env python3
"""Example 1 — parametric part templates → real STEP → GLB export (fully offline, no API key).

Uses only repository modules and the already-installed build123d / trimesh dependencies:
  * ais.templates  (10 built-in parametric part templates, real build123d models)
  * ais.export     (glTF 2.0 binary exporter)

Run from the repository root:

    python examples/01_templates_and_glb.py
    python examples/01_templates_and_glb.py --out-dir ./examples-out
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.export import export_glb_from_step  # noqa: E402
from ais.templates import build_template, export_step_bytes, template_ids  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out-dir",
        default=None,
        help="where to write spacer_standoff.step / .glb (default: a fresh temporary directory)",
    )
    args = parser.parse_args()

    out_dir = Path(args.out_dir) if args.out_dir else Path(tempfile.mkdtemp(prefix="ais-example-01-"))
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"Built-in templates ({len(template_ids())}): {', '.join(template_ids())}")

    # 1) Real build123d model with analytic cross-check (bbox / volume), using catalog default params.
    res = build_template("shaft_stepped")
    if not res.get("ok"):
        print("build_template failed:", res)
        return 1
    print(
        f"shaft_stepped: params={res['params']}, bbox={res['bbox_mm']['size']} mm, "
        f"volume={res['volume_mm3']:.3f} mm^3"
    )

    # 2) Real STEP bytes, then glTF 2.0 binary export from that STEP file.
    step_bytes = export_step_bytes("spacer_standoff")
    step_path = out_dir / "spacer_standoff.step"
    step_path.write_bytes(step_bytes)
    print(f"STEP written: {step_path.name} ({len(step_bytes)} bytes)")

    glb = export_glb_from_step(step_path, name="spacer_standoff")
    glb_path = out_dir / "spacer_standoff.glb"
    glb_path.write_bytes(glb.glb)
    assert glb.glb[:4] == b"glTF", "unexpected GLB magic"
    meta = glb.metadata
    print(
        f"GLB written: {glb_path.name} ({glb.byte_length} bytes), format={meta['format']}, "
        f"triangles={meta['mesh']['triangles']}, bbox={meta['bbox_source_mm']['size']}"
    )
    print(f"output directory: {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
