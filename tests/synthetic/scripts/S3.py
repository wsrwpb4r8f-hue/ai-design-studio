"""Deterministic reference script for synthetic part S3 (沉孔+侧孔连接块).

SYNTHETIC composite fixture (tests/synthetic/, NOT part of the public 10-part
tests/parts/ denominator and NOT an LLM benchmark score).

Geometry: box L×W×H (x 0..L, y 0..W, z 0..H); two Øhole_d vertical through
holes at (hole_x1, hole_y) and (hole_x2, hole_y) each with a Øcb_d × cb_depth
counterbore on the top (+z) face; one Øside_hole_d through hole along Y at
x = side_hole_x, z = side_hole_z (this exercises the axis-aware analytic
volume: the cut length is the box width W, not the height H).
"""

from build123d import *

PARAMS = {
    "length": 60.0,
    "width": 40.0,
    "height": 12.0,
    "hole_d": 5.0,
    "cb_d": 9.0,
    "cb_depth": 3.0,
    "hole_x1": 12.0,
    "hole_x2": 48.0,
    "hole_y": 20.0,
    "side_hole_d": 4.0,
    "side_hole_x": 30.0,
    "side_hole_z": 8.0,
}


def build(params):
    L = params["length"]
    W = params["width"]
    H = params["height"]
    d = params["hole_d"]
    cbd = params["cb_d"]
    cbdepth = params["cb_depth"]
    x1 = params["hole_x1"]
    x2 = params["hole_x2"]
    y = params["hole_y"]
    sd = params["side_hole_d"]
    sx = params["side_hole_x"]
    sz = params["side_hole_z"]

    with BuildPart() as bp:
        Box(L, W, H, align=(Align.MIN, Align.MIN, Align.MIN))
        # two counterbored vertical holes (counterbore on the +z top face)
        for x in (x1, x2):
            with Locations((x, y, H / 2)):
                Cylinder(d / 2, H, mode=Mode.SUBTRACT)
            with Locations((x, y, H - cbdepth / 2)):
                Cylinder(cbd / 2, cbdepth, mode=Mode.SUBTRACT)
        # one through hole along Y at x = side_hole_x, z = side_hole_z
        with Locations((sx, W / 2, sz)):
            Cylinder(sd / 2, W, rotation=(90, 0, 0), mode=Mode.SUBTRACT)
    return bp.part
