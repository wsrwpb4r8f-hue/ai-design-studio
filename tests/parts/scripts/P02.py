"""Hand-written reference script for P02 (L 形支架).

DETERMINISTIC REGRESSION FIXTURE for the sandbox -> build123d -> STEP/STL ->
measure -> C1-C5 -> parameter-edit pipeline. NOT an LLM benchmark score.
"""

from build123d import *

PARAMS = {
    "length": 80.0,
    "base_width": 50.0,
    "base_thickness": 8.0,
    "total_height": 60.0,
    "plate_thickness": 8.0,
    "hole_d": 5.0,
    "hole_x1": 20.0,
    "hole_x2": 60.0,
    "hole_y": 25.0,
    "upper_hole_z": 35.0,
}


def build(params):
    L = params["length"]
    W = params["base_width"]
    T = params["base_thickness"]
    H = params["total_height"]
    P = params["plate_thickness"]
    d = params["hole_d"]
    x1 = params["hole_x1"]
    x2 = params["hole_x2"]
    y = params["hole_y"]
    uz = params["upper_hole_z"]

    with BuildPart() as bp:
        # base plate: x 0..L, y 0..W, z 0..T
        Box(L, W, T, align=(Align.MIN, Align.MIN, Align.MIN))
        # vertical plate on the y=0 edge: x 0..L, y 0..P, z 0..H
        Box(L, P, H, align=(Align.MIN, Align.MIN, Align.MIN))
        # 2 through holes through the base along z
        with Locations((x1, y, T / 2), (x2, y, T / 2)):
            Cylinder(d / 2, T, mode=Mode.SUBTRACT)
        # 2 through holes through the vertical plate along y
        with Locations((x1, P / 2, uz), (x2, P / 2, uz)):
            Cylinder(d / 2, P, rotation=(90, 0, 0), mode=Mode.SUBTRACT)
    return bp.part
