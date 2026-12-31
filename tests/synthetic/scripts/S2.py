"""Deterministic reference script for synthetic part S2 (阶梯法兰盘).

SYNTHETIC composite fixture (tests/synthetic/, NOT part of the public 10-part
tests/parts/ denominator and NOT an LLM benchmark score).

Geometry: coaxial stepped flange along Z: base disk Øouter_d × base_thickness
(z 0..base_thickness) + coaxial boss Øboss_d × boss_height on top (total height
= base_thickness + boss_height); central Øbore_d through bore over the full
height; 6×Øbolt_d bolt holes through the base disk on PCD bolt_pcd starting at
start_angle (0° = +x).
"""

import math

from build123d import *

PARAMS = {
    "outer_d": 90.0,
    "base_thickness": 10.0,
    "boss_d": 60.0,
    "boss_height": 12.0,
    "bore_d": 24.0,
    "bolt_d": 7.0,
    "bolt_pcd": 72.0,
    "start_angle": 0.0,
}


def build(params):
    D = params["outer_d"]
    T = params["base_thickness"]
    D2 = params["boss_d"]
    H2 = params["boss_height"]
    B = params["bore_d"]
    bd = params["bolt_d"]
    pcd = params["bolt_pcd"]
    start = params["start_angle"]
    n = 6

    with BuildPart() as bp:
        # base disk: z 0..T
        Cylinder(D / 2, T, align=(Align.CENTER, Align.CENTER, Align.MIN))
        # coaxial boss on top: z T..T+H2
        with Locations((0, 0, T)):
            Cylinder(D2 / 2, H2, align=(Align.CENTER, Align.CENTER, Align.MIN))
        # central bore through the full height
        Cylinder(B / 2, T + H2, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
        # 6 bolt holes through the base disk on the bolt circle
        for i in range(n):
            a = math.radians(start + 360.0 * i / n)
            with Locations((pcd / 2 * math.cos(a), pcd / 2 * math.sin(a), 0)):
                Cylinder(bd / 2, T, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
    return bp.part
