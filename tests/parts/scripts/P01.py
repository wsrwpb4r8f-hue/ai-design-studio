"""Hand-written reference script for P01 (带孔安装板).

DETERMINISTIC REGRESSION FIXTURE for the sandbox -> build123d -> STEP/STL ->
measure -> C1-C5 -> parameter-edit pipeline. NOT an LLM benchmark score.
"""

from build123d import *

PARAMS = {
    "length": 100.0,
    "width": 60.0,
    "thickness": 8.0,
    "hole_d": 6.0,
    "hole_inset": 10.0,
    "corner_r": 5.0,
}


def build(params):
    L = params["length"]
    W = params["width"]
    T = params["thickness"]
    d = params["hole_d"]
    inset = params["hole_inset"]
    r = params["corner_r"]

    with BuildPart() as bp:
        with BuildSketch() as sk:
            Rectangle(L, W)
            with Locations(
                (inset - L / 2, inset - W / 2),
                (L - inset - L / 2, inset - W / 2),
                (inset - L / 2, W - inset - W / 2),
                (L - inset - L / 2, W - inset - W / 2),
            ):
                Circle(d / 2, mode=Mode.SUBTRACT)
        extrude(amount=T)
        if r > 0:
            fillet(bp.edges().filter_by(Axis.Z), radius=r)
    return bp.part
