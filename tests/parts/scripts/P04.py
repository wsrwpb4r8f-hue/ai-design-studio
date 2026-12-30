"""Hand-written reference script for P04 (矩形开口外壳).

DETERMINISTIC REGRESSION FIXTURE for the sandbox -> build123d -> STEP/STL ->
measure -> C1-C5 -> parameter-edit pipeline. NOT an LLM benchmark score.
"""

from build123d import *

PARAMS = {
    "length": 120.0,
    "width": 80.0,
    "height": 40.0,
    "wall_thickness": 3.0,
    "hole_d": 4.0,
    "hole_inset": 10.0,
}


def build(params):
    L = params["length"]
    W = params["width"]
    H = params["height"]
    wall = params["wall_thickness"]
    d = params["hole_d"]
    inset = params["hole_inset"]

    with BuildPart() as bp:
        Box(L, W, H, align=(Align.CENTER, Align.CENTER, Align.MIN))
        with Locations((0, 0, wall)):
            Box(L - 2 * wall, W - 2 * wall, H, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
        with Locations(
            (inset - L / 2, inset - W / 2, wall / 2),
            (L - inset - L / 2, inset - W / 2, wall / 2),
            (inset - L / 2, W - inset - W / 2, wall / 2),
            (L - inset - L / 2, W - inset - W / 2, wall / 2),
        ):
            Cylinder(d / 2, wall, mode=Mode.SUBTRACT)
    return bp.part
