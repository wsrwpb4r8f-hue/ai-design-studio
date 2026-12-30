"""Analytic volume sanity formulas for simple PartSpec shapes (C2).

Returns the exact nominal volume when the PartSpec is a single base body
(box / cylinder / tube) with additive box_array / subtractive holes, slots and
corner fillets. Returns ``None`` for multi-body unions (e.g. the L-bracket
base+plate) where C2 falls back to STEP-vs-model volume sanity (≤1e-6).
"""

from __future__ import annotations

import math
from typing import Any


def _res(vref: dict, pmap: dict[str, float]) -> float:
    if "param" in vref:
        return float(pmap[vref["param"]])
    return float(vref["literal"])


def _count_positions(feature: dict) -> int:
    pos = feature.get("positions", {})
    kind = pos.get("kind")
    if kind == "corners":
        return 4
    if kind == "polar_array":
        return int(pos.get("count", 0))
    if kind == "explicit_xy":
        return len(pos.get("points", []))
    return 1


def analytic_volume(spec: dict[str, Any]) -> float | None:
    if spec.get("part_type") == "enclosure":
        # Hollow shell cut is not expressible in PartSpec v1.0 features yet -> use sanity check.
        return None
    pmap = {p["name"]: float(p["value"]) for p in spec.get("parameters", [])}
    features = spec.get("features", [])
    bodies = [f for f in features if f.get("type") in ("box", "cylinder", "tube")]
    if len(bodies) != 1:
        return None
    base = bodies[0]
    btype = base["type"]
    bp = base["params"]
    if btype == "box":
        L, W, H = _res(bp["length"], pmap), _res(bp["width"], pmap), _res(bp["height"], pmap)
        vol = L * W * H
    elif btype == "cylinder":
        D, H = _res(bp["diameter"], pmap), _res(bp["height"], pmap)
        L = W = D
        vol = math.pi * (D / 2) ** 2 * H
    else:  # tube
        D, d_in, H = _res(bp["outer_diameter"], pmap), _res(bp["inner_diameter"], pmap), _res(bp["height"], pmap)
        L = W = D
        vol = math.pi * ((D / 2) ** 2 - (d_in / 2) ** 2) * H

    for f in features:
        t = f.get("type")
        fp = f.get("params", {})
        if t == "through_hole":
            d = _res(fp["diameter"], pmap)
            vol -= _count_positions(f) * math.pi * (d / 2) ** 2 * H
        elif t == "counterbored_hole":
            d = _res(fp["diameter"], pmap)
            cb_d = _res(fp["counterbore_diameter"], pmap)
            cb_depth = _res(fp["counterbore_depth"], pmap)
            n = _count_positions(f)
            vol -= n * (math.pi * (d / 2) ** 2 * (H - cb_depth) + math.pi * (cb_d / 2) ** 2 * cb_depth)
        elif t == "through_slot":
            sl, sw = _res(fp["length"], pmap), _res(fp["width"], pmap)
            vol -= _count_positions(f) * sl * sw * H
        elif t == "corner_fillet" and btype == "box":
            r = _res(fp["radius"], pmap)
            vol -= (4.0 - math.pi) * r * r * H
        elif t == "box_array":
            bl, bw, bh = _res(fp["length"], pmap), _res(fp["width"], pmap), _res(fp["height"], pmap)
            n = int(f.get("positions", {}).get("count", 1))
            vol += n * bl * bw * bh
    return float(vol)
