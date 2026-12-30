"""Hand-written reference script for P05 (阶梯轴).

DETERMINISTIC REGRESSION FIXTURE for the sandbox -> build123d -> STEP/STL ->
measure -> C1-C5 -> parameter-edit pipeline. NOT an LLM benchmark score.
"""

from build123d import *

PARAMS = {
    "total_length": 100.0,
    "middle_d": 20.0,
    "middle_length": 60.0,
    "end_d": 12.0,
}


def build(params):
    L = params["total_length"]
    D = params["middle_d"]
    ML = params["middle_length"]
    d = params["end_d"]
    end_len = (L - ML) / 2.0

    with BuildPart() as bp:
        # middle segment along X, centered at the origin
        Cylinder(D / 2, ML, rotation=(0, 90, 0))
        # two coaxial end segments
        for sx in (-1, 1):
            with Locations((sx * (ML / 2 + end_len / 2), 0, 0)):
                Cylinder(d / 2, end_len, rotation=(0, 90, 0))
    return bp.part
