"""L0 static check for AI-generated build123d scripts (docs/ARCHITECTURE.md §5.2).

Runs in the host process and does NOT execute the script. Enforces:
- script length <= max_script_bytes (default 8 KB)
- only whitelisted imports
- no eval/exec/compile/open/getattr/__import__/globals/locals/vars/input/...
- no dunder attribute access (``x.__class__`` etc.)
- script must define ``PARAMS`` (dict literal/expression) and ``def build(params)``
"""

from __future__ import annotations

import ast

from ais.engines.base import IMPORT_BLOCKED, SANDBOX_STATIC_REJECTED, SYNTAX_ERROR

# socket is importable ONLY so the runtime audit hook can refuse every
# socket/DNS operation with EXEC_NETWORK_BLOCKED (defense in depth).
ALLOWED_IMPORTS: frozenset[str] = frozenset(
    {
        "build123d",
        "math",
        "json",
        "typing",
        "dataclasses",
        "collections",
        "itertools",
        "functools",
        "copy",
        "numbers",
        "statistics",
        "time",
        "socket",
    }
)

FORBIDDEN_CALLS: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "open",
        "__import__",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "input",
        "breakpoint",
        "memoryview",
        "help",
        "exit",
        "quit",
    }
)

# build123d/OCCT export helpers write files through C++ (bypassing Python audit
# hooks), so user scripts must NOT call them — the runner exports the returned
# shape itself, inside the workdir only.
FORBIDDEN_WRITE_APIS: frozenset[str] = frozenset(
    {
        "export_step",
        "export_stl",
        "export_brep",
        "export_dxf",
        "export_svg",
        "export_gltf",
        "export_3mf",
        "export_html",
        "export_json",
        "export_iges",
        "save",
        "saveAs",
        "write",
        "write_text",
        "write_bytes",
    }
)


class StaticCheckError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def static_check_script(script: str, max_bytes: int = 8192) -> None:
    """Raise StaticCheckError if the script violates L0 rules."""
    if not isinstance(script, str) or not script.strip():
        raise StaticCheckError(SYNTAX_ERROR, "empty script")
    if len(script.encode("utf-8")) > max_bytes:
        raise StaticCheckError(SANDBOX_STATIC_REJECTED, f"script exceeds max size {max_bytes} bytes")
    try:
        tree = ast.parse(script, filename="<script>", mode="exec")
    except SyntaxError as exc:
        raise StaticCheckError(SYNTAX_ERROR, f"SyntaxError: {exc.msg} (line {exc.lineno})") from exc

    has_params = False
    has_build = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in ALLOWED_IMPORTS:
                    raise StaticCheckError(IMPORT_BLOCKED, f"import of module {alias.name!r} is not allowed")
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                raise StaticCheckError(IMPORT_BLOCKED, "relative imports are not allowed")
            top = (node.module or "").split(".")[0]
            if top not in ALLOWED_IMPORTS:
                raise StaticCheckError(IMPORT_BLOCKED, f"import from module {node.module!r} is not allowed")
            for alias in node.names:
                if alias.name in FORBIDDEN_WRITE_APIS:
                    raise StaticCheckError(SANDBOX_STATIC_REJECTED, f"file-writing API {alias.name} cannot be imported in scripts")
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Name) and fn.id in FORBIDDEN_CALLS:
                raise StaticCheckError(SANDBOX_STATIC_REJECTED, f"call to {fn.id}() is not allowed")
            if isinstance(fn, ast.Attribute) and fn.attr in FORBIDDEN_CALLS:
                raise StaticCheckError(SANDBOX_STATIC_REJECTED, f"call to .{fn.attr}() is not allowed")
            if isinstance(fn, ast.Name) and fn.id in FORBIDDEN_WRITE_APIS:
                raise StaticCheckError(SANDBOX_STATIC_REJECTED, f"file-writing API {fn.id}() is not allowed in scripts (runner exports inside workdir)")
            if isinstance(fn, ast.Attribute) and fn.attr in FORBIDDEN_WRITE_APIS:
                raise StaticCheckError(SANDBOX_STATIC_REJECTED, f"file-writing API .{fn.attr}() is not allowed in scripts (runner exports inside workdir)")
        elif isinstance(node, ast.Attribute):
            if node.attr in FORBIDDEN_WRITE_APIS:
                raise StaticCheckError(SANDBOX_STATIC_REJECTED, f"file-writing API .{node.attr} is not allowed in scripts")
            if node.attr.startswith("__"):
                raise StaticCheckError(SANDBOX_STATIC_REJECTED, f"dunder attribute access .{node.attr} is not allowed")
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_WRITE_APIS:
                raise StaticCheckError(SANDBOX_STATIC_REJECTED, f"file-writing API {node.id} is not allowed in scripts")
            if node.id.startswith("__") and node.id not in ("__name__",):
                raise StaticCheckError(SANDBOX_STATIC_REJECTED, f"dunder name {node.id} is not allowed")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "build":
                has_build = True

    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "PARAMS":
                    has_params = True
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.target.id == "PARAMS":
            has_params = True

    if not has_params:
        raise StaticCheckError(SANDBOX_STATIC_REJECTED, "script must define module-level PARAMS dict")
    if not has_build:
        raise StaticCheckError(SANDBOX_STATIC_REJECTED, "script must define build(params) -> Shape")


def static_check_params(script: str) -> dict | None:
    """Best-effort literal extraction of PARAMS defaults (no execution)."""
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return None
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "PARAMS":
                    try:
                        val = ast.literal_eval(stmt.value)
                        return val if isinstance(val, dict) else None
                    except Exception:
                        return None
    return None
