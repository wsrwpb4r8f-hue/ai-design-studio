"""Hand-written reference script for P09 (散热底座).

DETERMINISTIC REGRESSION FIXTURE for the sandbox -> build123d -> STEP/STL ->
measure -> C1-C5 -> parameter-edit pipeline. NOT an LLM benchmark score.
"""

from build123d import *

PARAMS = {
    "base_length": 60.0,
    "base_width": 60.0,
    "base_height": 5.0,
    "fin_length": 60.0,
    "fin_width": 2.0,
    "fin_height": 20.0,
    "fin_pitch": 12.0,
}


def build(params):
    BL = params["base_length"]
    BW = params["base_width"]
    BH = params["base_height"]
    FL = params["fin_length"]
    FW = params["fin_width"]
    FH = params["fin_height"]
    pitch = params["fin_pitch"]
    n = 5

    with BuildPart() as bp:
        Box(BL, BW, BH, align=(Align.CENTER, Align.CENTER, Align.MIN))
        for i in range(n):
            y = (i - (n - 1) / 2.0) * pitch
            with Locations((0, y, BH)):
                Box(FL, FW, FH, align=(Align.CENTER, Align.CENTER, Align.MIN))
    return bp.part
