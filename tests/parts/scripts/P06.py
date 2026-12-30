"""Hand-written reference script for P06 (带四孔圆盘).

DETERMINISTIC REGRESSION FIXTURE for the sandbox -> build123d -> STEP/STL ->
measure -> C1-C5 -> parameter-edit pipeline. NOT an LLM benchmark score.
"""

import math

from build123d import *

PARAMS = {
    "outer_d": 80.0,
    "thickness": 10.0,
    "bore_d": 20.0,
    "bolt_d": 8.0,
    "bolt_pcd": 60.0,
    "start_angle": 0.0,
}


def build(params):
    D = params["outer_d"]
    T = params["thickness"]
    B = params["bore_d"]
    bd = params["bolt_d"]
    pcd = params["bolt_pcd"]
    start = params["start_angle"]
    n = 4

    with BuildPart() as bp:
        Cylinder(D / 2, T)
        Cylinder(B / 2, T, mode=Mode.SUBTRACT)
        for i in range(n):
            a = math.radians(start + 360.0 * i / n)
            with Locations((pcd / 2 * math.cos(a), pcd / 2 * math.sin(a), 0)):
                Cylinder(bd / 2, T, mode=Mode.SUBTRACT)
    return bp.part
