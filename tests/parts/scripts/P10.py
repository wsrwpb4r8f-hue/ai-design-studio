"""Hand-written reference script for P10 (带沉孔连接板).

DETERMINISTIC REGRESSION FIXTURE for the sandbox -> build123d -> STEP/STL ->
measure -> C1-C5 -> parameter-edit pipeline. NOT an LLM benchmark score.
"""

from build123d import *

PARAMS = {
    "length": 100.0,
    "width": 50.0,
    "thickness": 10.0,
    "hole_d": 6.6,
    "counterbore_d": 11.0,
    "counterbore_depth": 4.0,
    "hole_x1": 25.0,
    "hole_x2": 75.0,
    "hole_y": 25.0,
}


def build(params):
    L = params["length"]
    W = params["width"]
    T = params["thickness"]
    d = params["hole_d"]
    cbd = params["counterbore_d"]
    cbdepth = params["counterbore_depth"]
    x1 = params["hole_x1"]
    x2 = params["hole_x2"]
    y = params["hole_y"]

    with BuildPart() as bp:
        Box(L, W, T, align=(Align.MIN, Align.MIN, Align.MIN))
        for x in (x1, x2):
            with Locations((x, y, T / 2)):
                Cylinder(d / 2, T, mode=Mode.SUBTRACT)
            with Locations((x, y, T - cbdepth / 2)):
                Cylinder(cbd / 2, cbdepth, mode=Mode.SUBTRACT)
    return bp.part
