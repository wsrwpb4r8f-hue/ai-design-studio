"""Deterministic reference script for synthetic part S1 (带凸台安装座).

SYNTHETIC composite fixture (tests/synthetic/, NOT part of the public 10-part
tests/parts/ denominator and NOT an LLM benchmark score).

Geometry: base plate L×W×T (x 0..L, y 0..W, z 0..T) + centered rectangular
boss boss_length×boss_width×boss_height on top (z T..T+boss_height); central
through bore Øbore_d through boss + base; 4×Øhole_d through holes in the base
corners at (inset, inset) from each edge.
"""

from build123d import *

PARAMS = {
    "length": 80.0,
    "width": 60.0,
    "base_thickness": 8.0,
    "boss_length": 40.0,
    "boss_width": 30.0,
    "boss_height": 15.0,
    "bore_d": 12.0,
    "hole_d": 6.0,
    "hole_inset": 10.0,
    "center_x": 40.0,
    "center_y": 30.0,
}


def build(params):
    L = params["length"]
    W = params["width"]
    T = params["base_thickness"]
    bl = params["boss_length"]
    bw = params["boss_width"]
    bh = params["boss_height"]
    bore = params["bore_d"]
    hd = params["hole_d"]
    inset = params["hole_inset"]
    cx = params["center_x"]
    cy = params["center_y"]

    with BuildPart() as bp:
        # base plate: x 0..L, y 0..W, z 0..T
        Box(L, W, T, align=(Align.MIN, Align.MIN, Align.MIN))
        # centered boss on the top face: z T..T+bh
        with Locations((cx, cy, T + bh / 2)):
            Box(bl, bw, bh)
        # central bore through boss + base (full height)
        with Locations((cx, cy, (T + bh) / 2)):
            Cylinder(bore / 2, T + bh, mode=Mode.SUBTRACT)
        # 4 corner through holes in the base plate
        for x, y in ((inset, inset), (L - inset, inset), (inset, W - inset), (L - inset, W - inset)):
            with Locations((x, y, T / 2)):
                Cylinder(hd / 2, T, mode=Mode.SUBTRACT)
    return bp.part
