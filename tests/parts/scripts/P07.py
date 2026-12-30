"""Hand-written reference script for P07 (法兰轴套).

DETERMINISTIC REGRESSION FIXTURE for the sandbox -> build123d -> STEP/STL ->
measure -> C1-C5 -> parameter-edit pipeline. NOT an LLM benchmark score.
"""

from build123d import *

PARAMS = {
    "body_d": 30.0,
    "flange_d": 45.0,
    "flange_thickness": 6.0,
    "total_length": 40.0,
    "bore_d": 18.0,
}


def build(params):
    D = params["body_d"]
    FD = params["flange_d"]
    FT = params["flange_thickness"]
    L = params["total_length"]
    B = params["bore_d"]

    with BuildPart() as bp:
        # flange at the bottom (z = 0 .. FT)
        Cylinder(FD / 2, FT, align=(Align.CENTER, Align.CENTER, Align.MIN))
        # body from the flange top to total_length (z = FT .. L)
        with Locations((0, 0, FT)):
            Cylinder(D / 2, L - FT, align=(Align.CENTER, Align.CENTER, Align.MIN))
        # through bore across the whole part
        Cylinder(B / 2, L, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
    return bp.part
