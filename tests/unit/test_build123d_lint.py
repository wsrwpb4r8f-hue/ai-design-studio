"""Unit tests for the pure-AST build123d 0.15.0 preflight lint (Wave 1 track 2).

Covers the three narrow counterexample classes, zero false positives on the
P01–P10 reference scripts and on legal P01-style plate-with-holes patterns,
and the static_check hand-off for syntax / forbidden-import errors.
"""

from __future__ import annotations

import pytest
from conftest import SCRIPTS_DIR

from ais.engines.base import IMPORT_BLOCKED, SYNTAX_ERROR
from ais.sandbox.build123d_lint import (
    CODE_BUILDPART_CLEAN_KWARG,
    CODE_EMPTY_SKETCH_FIRST_SUBTRACT,
    CODE_SKETCH_SUBTRACT_NO_BASE,
    LintIssue,
    lint_build123d_015,
    preflight_check_script,
)
from ais.sandbox.static_check import StaticCheckError

PART_IDS = [f"P{i:02d}" for i in range(1, 11)]


def _wrap(body: str, params: str = "PARAMS = {'length': 100.0}") -> str:
    """Wrap a build(params) body into a full valid script for preflight."""
    return (
        "from build123d import *\n\n"
        f"{params}\n\n\n"
        "def build(params):\n"
        "    L = params['length']\n"
        f"{body}\n"
    )


def _line_of(src: str, needle: str) -> int:
    for i, line in enumerate(src.splitlines(), start=1):
        if needle in line:
            return i
    raise AssertionError(f"needle not found: {needle!r}")


# ---------------------------------------------------------------------------
# Counterexample class 1: empty sketch / first op Mode.SUBTRACT
# ---------------------------------------------------------------------------
def test_first_op_direct_subtract_in_empty_sketch_is_flagged():
    src = _wrap(
        "    with BuildPart() as bp:\n"
        "        with BuildSketch() as sk:\n"
        "            Circle(5, mode=Mode.SUBTRACT)\n"
        "        extrude(amount=5)\n"
        "    return bp.part"
    )
    issues = lint_build123d_015(src)
    assert len(issues) == 1
    issue = issues[0]
    assert isinstance(issue, LintIssue)
    assert issue.code == CODE_EMPTY_SKETCH_FIRST_SUBTRACT
    assert issue.line == _line_of(src, "Circle(5, mode=Mode.SUBTRACT)")
    assert issue.severity == "error"
    assert "Nothing to subtract from" in issue.message
    assert issue.suggestion
    # No part numbers / fixture references in user-facing text.
    assert "P01" not in issue.message and "P01" not in issue.suggestion


@pytest.mark.parametrize(
    "shape",
    ["Circle(5", "Rectangle(10, 5", "SlotOverall(20, 5", "Polygon((0, 0), (1, 0), (0, 1))", "RegularPolygon(5, 6"],
)
def test_first_op_subtract_any_2d_shape_is_flagged(shape):
    call = shape if shape.endswith(")") else shape + ", mode=Mode.SUBTRACT)"
    if shape.endswith(")"):
        call = shape[:-1] + ", mode=Mode.SUBTRACT)"
    src = _wrap(
        "    with BuildPart() as bp:\n"
        "        with BuildSketch() as sk:\n"
        f"            {call}\n"
        "        extrude(amount=5)\n"
        "    return bp.part"
    )
    issues = lint_build123d_015(src)
    assert [i.code for i in issues] == [CODE_EMPTY_SKETCH_FIRST_SUBTRACT]


def test_first_op_subtract_with_plane_placement_is_still_flagged():
    # build123d 0.15.0: even BuildSketch(Plane.XZ) starts empty and raises.
    src = _wrap(
        "    with BuildPart() as bp:\n"
        "        with BuildSketch(Plane.XZ) as sk:\n"
        "            Rectangle(10, 5, mode=Mode.SUBTRACT)\n"
        "        extrude(amount=5)\n"
        "    return bp.part"
    )
    assert [i.code for i in lint_build123d_015(src)] == [CODE_EMPTY_SKETCH_FIRST_SUBTRACT]


def test_first_op_subtract_before_later_add_is_flagged():
    # Order matters: subtracting first then adding still fails at runtime.
    src = _wrap(
        "    with BuildPart() as bp:\n"
        "        with BuildSketch() as sk:\n"
        "            Circle(5, mode=Mode.SUBTRACT)\n"
        "            Rectangle(20, 20)\n"
        "        extrude(amount=5)\n"
        "    return bp.part"
    )
    assert [i.code for i in lint_build123d_015(src)] == [CODE_EMPTY_SKETCH_FIRST_SUBTRACT]


# ---------------------------------------------------------------------------
# Counterexample class 2: Locations(subtract) with no ADD base in the sketch
# ---------------------------------------------------------------------------
def test_locations_subtract_without_any_base_is_flagged():
    src = _wrap(
        "    with BuildPart() as bp:\n"
        "        with BuildSketch() as sk:\n"
        "            with Locations((10, 10)):\n"
        "                Circle(3, mode=Mode.SUBTRACT)\n"
        "        extrude(amount=5)\n"
        "    return bp.part"
    )
    issues = lint_build123d_015(src)
    assert len(issues) == 1
    issue = issues[0]
    assert issue.code == CODE_SKETCH_SUBTRACT_NO_BASE
    assert issue.line == _line_of(src, "Circle(3, mode=Mode.SUBTRACT)")
    assert "Nothing to subtract from" in issue.message
    assert issue.suggestion


def test_locations_subtract_in_empty_loop_is_flagged_once():
    src = _wrap(
        "    with BuildPart() as bp:\n"
        "        with BuildSketch() as sk:\n"
        "            for i in range(4):\n"
        "                with Locations((i * 10, 0)):\n"
        "                    Rectangle(4, 4, mode=Mode.SUBTRACT)\n"
        "        extrude(amount=5)\n"
        "    return bp.part"
    )
    issues = lint_build123d_015(src)
    assert [i.code for i in issues] == [CODE_SKETCH_SUBTRACT_NO_BASE]
    assert issues[0].line == _line_of(src, "Rectangle(4, 4, mode=Mode.SUBTRACT)")


def test_second_empty_sketch_is_flagged_even_after_another_sketch_added():
    # The first BuildSketch's Rectangle does NOT populate the second sketch.
    src = _wrap(
        "    with BuildPart() as bp:\n"
        "        with BuildSketch() as sk1:\n"
        "            Rectangle(20, 20)\n"
        "        extrude(amount=5)\n"
        "        with BuildSketch(Plane.XY.offset(5)) as sk2:\n"
        "            with Locations((0, 0)):\n"
        "                Circle(3, mode=Mode.SUBTRACT)\n"
        "        extrude(amount=-2, mode=Mode.SUBTRACT)\n"
        "    return bp.part"
    )
    issues = lint_build123d_015(src)
    assert [i.code for i in issues] == [CODE_SKETCH_SUBTRACT_NO_BASE]
    assert issues[0].line == _line_of(src, "Circle(3, mode=Mode.SUBTRACT)")


# ---------------------------------------------------------------------------
# Counterexample class 3: hallucinated BuildPart(clean=...)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("value", ["True", "False", "0"])
def test_buildpart_clean_kwarg_is_flagged(value):
    src = _wrap(
        f"    with BuildPart(clean={value}) as bp:\n"
        "        Box(10, 10, 10)\n"
        "    return bp.part"
    )
    issues = lint_build123d_015(src)
    assert len(issues) == 1
    issue = issues[0]
    assert issue.code == CODE_BUILDPART_CLEAN_KWARG
    assert issue.line == _line_of(src, "BuildPart(clean=")
    assert "0.15.0" in issue.message
    assert "clean" in issue.message
    assert issue.suggestion


def test_buildpart_clean_kwarg_detected_via_attribute_call():
    src = _wrap(
        "    with build123d.BuildPart(clean=True) as bp:\n"
        "        Box(10, 10, 10)\n"
        "    return bp.part"
    )
    assert [i.code for i in lint_build123d_015(src)] == [CODE_BUILDPART_CLEAN_KWARG]


def test_multiple_issues_are_sorted_by_line():
    src = _wrap(
        "    with BuildPart(clean=True) as bp:\n"
        "        with BuildSketch() as sk:\n"
        "            Circle(5, mode=Mode.SUBTRACT)\n"
        "        extrude(amount=5)\n"
        "    return bp.part"
    )
    issues = lint_build123d_015(src)
    assert [i.code for i in issues] == [
        CODE_BUILDPART_CLEAN_KWARG,
        CODE_EMPTY_SKETCH_FIRST_SUBTRACT,
    ]
    assert issues[0].line < issues[1].line


# ---------------------------------------------------------------------------
# Legal patterns: zero false positives
# ---------------------------------------------------------------------------
def test_legal_plate_with_holes_is_clean():
    src = _wrap(
        "    with BuildPart() as bp:\n"
        "        with BuildSketch() as sk:\n"
        "            Rectangle(L, L / 2)\n"
        "            with Locations((10, 10), (-10, -10)):\n"
        "                Circle(3, mode=Mode.SUBTRACT)\n"
        "        extrude(amount=8)\n"
        "    return bp.part"
    )
    assert lint_build123d_015(src) == []
    assert preflight_check_script(src) == []


def test_add_inside_locations_then_subtract_is_clean():
    src = _wrap(
        "    with BuildPart() as bp:\n"
        "        with BuildSketch() as sk:\n"
        "            with Locations((0, 0)):\n"
        "                Rectangle(30, 20)\n"
        "            with Locations((10, 0)):\n"
        "                Circle(3, mode=Mode.SUBTRACT)\n"
        "        extrude(amount=5)\n"
        "    return bp.part"
    )
    assert lint_build123d_015(src) == []


def test_loop_add_then_loop_subtract_is_clean():
    src = _wrap(
        "    with BuildPart() as bp:\n"
        "        with BuildSketch() as sk:\n"
        "            for i in range(2):\n"
        "                with Locations((i * 20, 0)):\n"
        "                    Rectangle(10, 10)\n"
        "            for i in range(2):\n"
        "                with Locations((i * 20, 0)):\n"
        "                    Circle(2, mode=Mode.SUBTRACT)\n"
        "        extrude(amount=5)\n"
        "    return bp.part"
    )
    assert lint_build123d_015(src) == []


def test_unknown_helper_before_subtract_is_not_flagged_conservatively():
    # `add(...)` may populate the sketch; stay conservative and stay silent.
    src = _wrap(
        "    with BuildPart() as bp:\n"
        "        with BuildSketch() as sk:\n"
        "            add(some_sketch)\n"
        "            with Locations((0, 0)):\n"
        "                Circle(3, mode=Mode.SUBTRACT)\n"
        "        extrude(amount=5)\n"
        "    return bp.part"
    )
    assert lint_build123d_015(src) == []


def test_buildpart_mode_subtract_is_not_clean_kwarg():
    src = _wrap(
        "    with BuildPart() as bp:\n"
        "        Box(20, 20, 10)\n"
        "        with Locations((0, 0, 5)):\n"
        "            Box(5, 5, 5, mode=Mode.SUBTRACT)\n"
        "    return bp.part"
    )
    assert lint_build123d_015(src) == []


# ---------------------------------------------------------------------------
# P01–P10 reference scripts: 10/10 zero false positives
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("part_id", PART_IDS)
def test_reference_script_zero_false_positive(part_id):
    script = (SCRIPTS_DIR / f"{part_id}.py").read_text(encoding="utf-8")
    assert lint_build123d_015(script) == []
    assert preflight_check_script(script) == []


def test_p01_to_p10_zero_false_positive_raw_count():
    results = {}
    for pid in PART_IDS:
        script = (SCRIPTS_DIR / f"{pid}.py").read_text(encoding="utf-8")
        results[pid] = preflight_check_script(script)
    passing = sum(1 for issues in results.values() if not issues)
    print(f"BUILD123D_LINT_P01_P10: {passing}/{len(PART_IDS)} PASS (0 false positives)")
    assert passing == 10, {pid: [i.to_dict() for i in v] for pid, v in results.items() if v}


# ---------------------------------------------------------------------------
# Pure AST + static_check hand-off
# ---------------------------------------------------------------------------
def test_syntax_error_is_handed_off_to_static_check():
    bad = "def build(params):\n    return 1 +\n"
    # lint itself never raises on unparseable source (static_check owns it).
    assert lint_build123d_015(bad) == []
    with pytest.raises(StaticCheckError) as ei:
        preflight_check_script(bad)
    assert ei.value.code == SYNTAX_ERROR


def test_forbidden_import_is_rejected_by_preflight():
    src = "import os\n" + _wrap("    return None")
    assert lint_build123d_015(src) == []
    with pytest.raises(StaticCheckError) as ei:
        preflight_check_script(src)
    assert ei.value.code == IMPORT_BLOCKED


def test_missing_params_or_build_is_rejected_by_preflight():
    with pytest.raises(StaticCheckError):
        preflight_check_script("from build123d import *\nBox(1, 1, 1)\n")


def test_lint_never_executes_the_script():
    # ZeroDivisionError at module import time would blow up if lint ran code.
    src = _wrap(
        "    with BuildPart() as bp:\n"
        "        Box(10, 10, 10)\n"
        "    return bp.part",
        params="PARAMS = {'length': 100.0}\nboom = 1 / 0",
    )
    assert lint_build123d_015(src) == []
    assert preflight_check_script(src) == []


def test_empty_and_non_string_input_returns_empty_list():
    assert lint_build123d_015("") == []
    assert lint_build123d_015("   \n") == []
    assert lint_build123d_015(None) == []  # type: ignore[arg-type]
