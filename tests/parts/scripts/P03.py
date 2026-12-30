"""Hand-written reference script for P03 (圆形法兰).

DETERMINISTIC REGRESSION FIXTURE for the sandbox -> build123d -> STEP/STL ->
measure -> C1-C5 -> parameter-edit pipeline. NOT an LLM benchmark score.
"""

import math

from build123d import *

PARAMS = {
    "outer_d": 120.0,
    "thickness": 12.0,
    "bore_d": 40.0,
    "bolt_d": 10.0,
    "bolt_pcd": 90.0,
    "start_angle": 0.0,
    "bolt_count": 6,
}


def build(params):
    D = params["outer_d"]
    T = params["thickness"]
    B = params["bore_d"]
    bd = params["bolt_d"]
    pcd = params["bolt_pcd"]
    start = params["start_angle"]
    n = int(params.get("bolt_count", 6))

    with BuildPart() as bp:
        Cylinder(D / 2, T)
        Cylinder(B / 2, T, mode=Mode.SUBTRACT)
        for i in range(n):
            a = math.radians(start + 360.0 * i / n)
            with Locations((pcd / 2 * math.cos(a), pcd / 2 * math.sin(a), 0)):
                Cylinder(bd / 2, T, mode=Mode.SUBTRACT)
    return bp.part
