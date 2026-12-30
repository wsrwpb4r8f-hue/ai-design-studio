"""Hardcoded C1-C5 geometry self-check (docs/ARCHITECTURE.md §6.2)."""

from ais.checks.assertions import (
    TOL_LINEAR_MM,
    all_gates_pass,
    check_c1,
    check_c2,
    check_c3,
    check_c4,
    check_c5_approx,
    check_c5_declared,
    checks_summary,
    expected_bbox,
    expected_holes,
    gate_failures,
    run_checks,
)
from ais.checks.wall_thickness import METHOD_NAME, approximate_min_wall

__all__ = [
    "METHOD_NAME",
    "TOL_LINEAR_MM",
    "all_gates_pass",
    "approximate_min_wall",
    "check_c1",
    "check_c2",
    "check_c3",
    "check_c4",
    "check_c5_approx",
    "check_c5_declared",
    "checks_summary",
    "expected_bbox",
    "expected_holes",
    "gate_failures",
    "run_checks",
]
