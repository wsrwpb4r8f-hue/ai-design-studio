"""Pure-AST preflight lint for AI-generated build123d 0.15.0 scripts.

Wave 1 track 2 (plan C): narrow, conservative, no-execution checks that catch
the recurring build123d 0.15.0 code-generation mistakes BEFORE the script is
handed to the sandbox. This module never imports or executes build123d; it only
parses the source with ``ast``.

Rules (each issue carries ``code``, ``line``, ``message`` and ``suggestion``):

1. ``B123D015_EMPTY_SKETCH_FIRST_SUBTRACT``
   Inside ``with BuildSketch(...)`` the first 2D sketch-shape call (e.g.
   ``Rectangle`` / ``Circle`` / ``SlotOverall`` / ``Polygon`` /
   ``RegularPolygon``) uses ``mode=Mode.SUBTRACT`` directly on an empty sketch.
   build123d 0.15.0 raises ``RuntimeError: Nothing to subtract from``.

2. ``B123D015_SKETCH_SUBTRACT_NO_BASE``
   Inside ``with BuildSketch(...)`` a ``with Locations(...)`` block calls
   ``Circle`` / ``Rectangle`` (or any other 2D sketch shape) with
   ``mode=Mode.SUBTRACT`` and the same ``BuildSketch`` has NO preceding ADD
   shape at all. Same runtime failure (``Nothing to subtract from``).

   Conservative by construction: only flagged when the sketch block literally
   has no earlier ADD base shape, no unknown helper call (e.g. ``add(...)``)
   before the subtract, and no dynamic ``*args`` placement. A legal plate such
   as ``Rectangle(L, W)`` followed by
   ``with Locations(...): Circle(d / 2, mode=Mode.SUBTRACT)`` is NEVER flagged.

3. ``B123D015_BUILDPART_CLEAN_KWARG``
   ``BuildPart(clean=...)`` — hallucinated keyword. build123d 0.15.0's
   ``BuildPart.__init__`` accepts only ``*placements`` and ``mode``; passing
   ``clean=`` raises ``TypeError: BuildPart.__init__() got an unexpected
   keyword argument 'clean'``.

``preflight_check_script(script)`` chains the L0 static check
(``ais.sandbox.static_check.static_check_script``, which raises
``StaticCheckError`` for syntax errors / forbidden imports / missing
``PARAMS`` or ``build``) and then ``lint_build123d_015``.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

from ais.sandbox.static_check import static_check_script

CODE_EMPTY_SKETCH_FIRST_SUBTRACT = "B123D015_EMPTY_SKETCH_FIRST_SUBTRACT"
CODE_SKETCH_SUBTRACT_NO_BASE = "B123D015_SKETCH_SUBTRACT_NO_BASE"
CODE_BUILDPART_CLEAN_KWARG = "B123D015_BUILDPART_CLEAN_KWARG"

# 2D sketch object constructors in build123d 0.15.0 (BuildSketch algebra).
SKETCH_2D_SHAPES: frozenset[str] = frozenset(
    {
        "Rectangle",
        "RectangleRounded",
        "Circle",
        "Ellipse",
        "SlotOverall",
        "SlotArc",
        "SlotCenterPoint",
        "SlotCenterToCenter",
        "Polygon",
        "RegularPolygon",
        "Triangle",
        "Trapezoid",
        "Text",
    }
)

LOCATION_CONTEXTS: frozenset[str] = frozenset(
    {"Locations", "GridLocations", "PolarLocations"}
)

# Builder contexts that open a separate scope; never attributed to the
# enclosing BuildSketch block.
SEPARATE_BUILDER_CONTEXTS: frozenset[str] = frozenset(
    {"BuildSketch", "BuildPart", "BuildLine", "BuildCurve", "BuildAssembly"}
)

_SUGGEST_FIRST = (
    "Draw the base face first inside BuildSketch (Rectangle/Circle with the "
    "default ADD mode), then open holes with Locations(...) + "
    "Mode.SUBTRACT. To cut a 3D solid instead, build a sketch on the face and "
    "call extrude(..., mode=Mode.SUBTRACT) inside BuildPart."
)
_SUGGEST_NO_BASE = (
    "A BuildSketch starts empty: add a base face (e.g. Rectangle(L, W)) in the "
    "same BuildSketch before Locations(...) + Mode.SUBTRACT, or move the "
    "subtract into BuildPart as extrude(..., mode=Mode.SUBTRACT)."
)
_SUGGEST_CLEAN = (
    "Remove the clean= keyword argument; BuildPart() in build123d 0.15.0 "
    "takes only *placements and mode. Use the resulting bp.part directly."
)


@dataclass(frozen=True)
class LintIssue:
    """One pure-AST lint finding (never a runtime result)."""

    code: str
    line: int
    message: str
    suggestion: str = ""
    severity: str = "error"

    def to_dict(self) -> dict[str, str | int]:
        return {
            "code": self.code,
            "line": self.line,
            "message": self.message,
            "suggestion": self.suggestion,
            "severity": self.severity,
        }


def _call_name(call: ast.Call) -> str | None:
    fn = call.func
    if isinstance(fn, ast.Name):
        return fn.id
    if isinstance(fn, ast.Attribute):
        return fn.attr
    return None


def _is_subtract_mode_expr(node: ast.expr | None) -> bool:
    """True for Mode.SUBTRACT / build123d.Mode.SUBTRACT / Mode['SUBTRACT']."""
    if isinstance(node, ast.Attribute):
        return node.attr == "SUBTRACT"
    if isinstance(node, ast.Subscript):
        sl = node.slice
        return isinstance(sl, ast.Constant) and sl.value == "SUBTRACT"
    return False


def _call_mode_is_subtract(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg == "mode" and _is_subtract_mode_expr(kw.value):
            return True
    return False


# Event tuples produced while scanning a BuildSketch body in source order:
#   ("shape", call_node, in_locations)
#   ("other_call", call_node, in_locations)
#   ("uncertain", None, in_locations)
def _scan_stmts(
    stmts: list[ast.stmt], in_locations: bool = False
) -> list[tuple[str, ast.Call | None, bool]]:
    events: list[tuple[str, ast.Call | None, bool]] = []
    for stmt in stmts:
        if isinstance(stmt, ast.With):
            ctx_names: list[str | None] = []
            for item in stmt.items:
                ctx = item.context_expr
                ctx_names.append(_call_name(ctx) if isinstance(ctx, ast.Call) else None)
            if any(n in SEPARATE_BUILDER_CONTEXTS for n in ctx_names):
                # Nested builder block: its own BuildSketch/BuildPart scope.
                continue
            if ctx_names and all(n in LOCATION_CONTEXTS for n in ctx_names):
                events.extend(_scan_stmts(stmt.body, in_locations=True))
            else:
                events.append(("uncertain", None, in_locations))
        elif isinstance(stmt, ast.For):
            events.extend(_scan_stmts(stmt.body, in_locations))
            events.extend(_scan_stmts(stmt.orelse, in_locations))
        elif isinstance(stmt, ast.While):
            events.extend(_scan_stmts(stmt.body, in_locations))
            events.extend(_scan_stmts(stmt.orelse, in_locations))
        elif isinstance(stmt, ast.If):
            events.extend(_scan_stmts(stmt.body, in_locations))
            events.extend(_scan_stmts(stmt.orelse, in_locations))
        elif isinstance(stmt, ast.Try):
            events.extend(_scan_stmts(stmt.body, in_locations))
            for handler in stmt.handlers:
                events.extend(_scan_stmts(handler.body, in_locations))
            events.extend(_scan_stmts(stmt.orelse, in_locations))
            events.extend(_scan_stmts(stmt.finalbody, in_locations))
        else:
            call: ast.Call | None = None
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                call = stmt.value
            elif isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call):
                if any(isinstance(t, (ast.Name, ast.Attribute)) for t in stmt.targets):
                    call = stmt.value
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.value, ast.Call):
                call = stmt.value
            if call is not None:
                name = _call_name(call)
                if name in SKETCH_2D_SHAPES:
                    events.append(("shape", call, in_locations))
                else:
                    events.append(("other_call", call, in_locations))
    return events


def _check_build_sketch_bodies(tree: ast.AST) -> list[LintIssue]:
    issues: list[LintIssue] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.With):
            continue
        for item in node.items:
            ctx = item.context_expr
            if not (isinstance(ctx, ast.Call) and _call_name(ctx) == "BuildSketch"):
                continue
            if any(isinstance(a, ast.Starred) for a in list(ctx.args) + [kw.value for kw in ctx.keywords]):
                # Dynamic placement args: be conservative and skip this block.
                continue
            events = _scan_stmts(node.body)
            first_idx = next(
                (i for i, ev in enumerate(events) if ev[0] == "shape"), None
            )
            if first_idx is None:
                continue
            # Conservative: any uncertain construct or unknown helper call
            # (e.g. add(...), offset(...)) earlier in the sketch may provide a
            # base face -> do not flag.
            if any(ev[0] in ("uncertain", "other_call") for ev in events[:first_idx]):
                continue
            shape_call = events[first_idx][1]
            in_locations = events[first_idx][2]
            assert shape_call is not None
            if not _call_mode_is_subtract(shape_call):
                continue
            shape_name = _call_name(shape_call) or "shape"
            line = shape_call.lineno
            if in_locations:
                issues.append(
                    LintIssue(
                        code=CODE_SKETCH_SUBTRACT_NO_BASE,
                        line=line,
                        message=(
                            f"BuildSketch has no ADD base face before "
                            f"Locations(...) + {shape_name}(mode=Mode.SUBTRACT): "
                            f"subtracting from an empty sketch raises "
                            f"'Nothing to subtract from' in build123d 0.15.0."
                        ),
                        suggestion=_SUGGEST_NO_BASE,
                    )
                )
            else:
                issues.append(
                    LintIssue(
                        code=CODE_EMPTY_SKETCH_FIRST_SUBTRACT,
                        line=line,
                        message=(
                            f"First 2D shape in BuildSketch is "
                            f"{shape_name}(mode=Mode.SUBTRACT): the sketch is "
                            f"still empty, so build123d 0.15.0 raises "
                            f"'Nothing to subtract from'."
                        ),
                        suggestion=_SUGGEST_FIRST,
                    )
                )
    return issues


def _check_build_part_clean_kwarg(tree: ast.AST) -> list[LintIssue]:
    issues: list[LintIssue] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if _call_name(node) != "BuildPart":
            continue
        if any(kw.arg == "clean" for kw in node.keywords):
            issues.append(
                LintIssue(
                    code=CODE_BUILDPART_CLEAN_KWARG,
                    line=node.lineno,
                    message=(
                        "BuildPart() called with a clean= keyword argument: "
                        "build123d 0.15.0 does not support this parameter "
                        "(TypeError: unexpected keyword argument 'clean')."
                    ),
                    suggestion=_SUGGEST_CLEAN,
                )
            )
    return issues


def lint_build123d_015(script: str) -> list[LintIssue]:
    """Pure-AST lint for build123d 0.15.0 script mistakes. Never executes.

    Returns a list of ``LintIssue`` sorted by ``(line, code)``. A script that
    cannot be parsed (SyntaxError) returns an empty list here; syntax errors
    are owned by ``static_check_script`` (use ``preflight_check_script`` to
    run both).
    """
    if not isinstance(script, str) or not script.strip():
        return []
    try:
        tree = ast.parse(script, filename="<script>", mode="exec")
    except SyntaxError:
        return []
    issues = _check_build_sketch_bodies(tree) + _check_build_part_clean_kwarg(tree)
    issues.sort(key=lambda i: (i.line, i.code))
    return issues


def preflight_check_script(script: str, max_bytes: int = 8192) -> list[LintIssue]:
    """Full preflight: L0 static check first (raises ``StaticCheckError``),
    then the build123d 0.15.0 AST lint. Returns ``[]`` when clean."""
    static_check_script(script, max_bytes=max_bytes)
    return lint_build123d_015(script)
