"""Hand-written reference script for P08 (带槽桥接块).

DETERMINISTIC REGRESSION FIXTURE for the sandbox -> build123d -> STEP/STL ->
measure -> C1-C5 -> parameter-edit pipeline. NOT an LLM benchmark score.
"""

from build123d import *

PARAMS = {
    "length": 80.0,
    "width": 40.0,
    "height": 20.0,
    "slot_length": 20.0,
    "slot_width": 20.0,
    "hole_d": 6.0,
}


def build(params):
    L = params["length"]
    W = params["width"]
    H = params["height"]
    sl = params["slot_length"]
    sw = params["slot_width"]
    d = params["hole_d"]

    with BuildPart() as bp:
        Box(L, W, H, align=(Align.MIN, Align.MIN, Align.MIN))
        # centered square through slot
        with Locations((L / 2, W / 2, H / 2)):
            Box(sl, sw, H, align=(Align.CENTER, Align.CENTER, Align.CENTER), mode=Mode.SUBTRACT)
        # four through holes at (10,10), (70,10), (10,30), (70,30)
        with Locations((10, 10, H / 2), (70, 10, H / 2), (10, 30, H / 2), (70, 30, H / 2)):
            Cylinder(d / 2, H, mode=Mode.SUBTRACT)
    return bp.part
