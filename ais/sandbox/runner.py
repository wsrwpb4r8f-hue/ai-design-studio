#!/usr/bin/env python3
"""Sandbox child runner — executed as ``python -I -B runner.py ...`` in a fresh session.

Security layers active inside this process:
  * sys.addaudithook blocks socket/DNS, subprocess/exec/fork, writes outside
    the task workdir and reads outside the allowed roots (stdlib / site-packages
    / workdir / system libs).
  * user script runs with restricted builtins (no open/eval/exec/getattr/...)
    and a whitelist-only ``__import__``.
  * environment was already cleared by the parent gateway (no API keys).

Writes ``result.json`` (always, even on failure) and exits 0; hard kills
(CPU/FSIZE/wall timeout) are classified by the parent gateway from the
returncode / signal.
"""

from __future__ import annotations

import argparse
import builtins
import json
import os
import sys
import traceback

REAL_OPEN = builtins.open
REAL_IMPORT = builtins.__import__

ALLOWED_IMPORTS = frozenset(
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
        "socket",  # allowed to import ONLY so the audit hook can refuse socket/DNS use
    }
)

NETWORK_EVENTS = frozenset(
    {
        "socket.__new__",
        "socket.connect",
        "socket.bind",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyname_ex",
        "socket.gethostbyaddr",
        "socket.getnameinfo",
        "socket.sendto",
        "socket.sendmsg",
        "socket.sethostname",
        "urllib.Request",
        "http.client.connect",
        "ftplib.connect",
        "smtplib.connect",
        "imaplib.open",
        "poplib.connect",
        "telnetlib.Telnet.open",
    }
)

PROCESS_EVENTS = frozenset(
    {
        "subprocess.Popen",
        "os.system",
        "os.exec",
        "os.posix_spawn",
        "os.spawn",
        "os.fork",
        "os.forkpty",
        "pty.spawn",
        "os.startfile",
    }
)

FS_MUTATION_EVENTS = frozenset(
    {
        "os.remove",
        "os.rename",
        "os.rmdir",
        "os.mkdir",
        "os.chmod",
        "os.chown",
        "os.truncate",
        "os.link",
        "os.symlink",
        "os.utime",
        "shutil.rmtree",
        "shutil.move",
        "shutil.copyfile",
    }
)

WORKDIR = ""
READ_ROOTS: list[str] = []
BLOCKED: list[str] = []


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _under(path: str, root: str) -> bool:
    """True when ``path`` equals ``root`` or is inside it (SEP-aware on Windows)."""
    p = _norm(path)
    r = _norm(root)
    if p == r:
        return True
    if not r.endswith(os.sep):
        r = r + os.sep
    return p.startswith(r)


def _is_devnull(real: str) -> bool:
    low = real.lower()
    if low in ("/dev/null", "nul", "\\\\.\\nul", "nul:"):
        return True
    try:
        return _norm(real) == _norm(os.devnull)
    except Exception:
        return False


def _in_roots(path: str, roots: list[str]) -> bool:
    return any(_under(path, r) for r in roots)


def _real(path) -> str:
    try:
        return os.path.realpath(os.path.abspath(os.fspath(path)))
    except Exception:
        return ""


def _is_write(mode, flags) -> bool:
    if isinstance(mode, str) and any(ch in mode for ch in "wax+"):
        return True
    if isinstance(flags, int):
        wflag = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
        if flags & wflag:
            return True
    return False


def _audit_hook(event: str, args) -> None:
    if event in NETWORK_EVENTS:
        BLOCKED.append(f"{event}:{args[:1]!r}"[:200])
        raise PermissionError(f"SANDBOX_NETWORK_BLOCKED: {event} is denied by sandbox")

    if event in PROCESS_EVENTS:
        BLOCKED.append(f"{event}"[:200])
        raise PermissionError(f"SANDBOX_SUBPROCESS_BLOCKED: {event} is denied by sandbox")

    if event == "open":
        path, mode, flags = (list(args) + [None, None, None])[:3]
        if isinstance(path, int):
            return
        real = _real(path)
        if not real:
            return
        if _is_write(mode, flags):
            if _is_devnull(real):
                return
            if not _under(real, WORKDIR):
                BLOCKED.append(f"open-write:{real}"[:200])
                raise PermissionError(f"SANDBOX_FS_BLOCKED: write outside workdir denied: {real}")
        else:
            if _is_devnull(real):
                return
            if not _in_roots(real, READ_ROOTS):
                BLOCKED.append(f"open-read:{real}"[:200])
                raise PermissionError(f"SANDBOX_FS_BLOCKED: read outside allowed roots denied: {real}")
        return

    if event in FS_MUTATION_EVENTS:
        for a in args:
            if isinstance(a, (str, bytes, os.PathLike)):
                real = _real(a)
                if real and not _under(real, WORKDIR):
                    BLOCKED.append(f"{event}:{real}"[:200])
                    raise PermissionError(f"SANDBOX_FS_BLOCKED: {event} outside workdir denied: {real}")


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level:
        raise ImportError(f"IMPORT_BLOCKED: relative import of {name!r} denied")
    top = str(name).split(".")[0]
    if top not in ALLOWED_IMPORTS:
        raise ImportError(f"IMPORT_BLOCKED: module {name!r} not in import whitelist")
    return REAL_IMPORT(name, globals, locals, fromlist, level)


def _safe_open(file, mode="r", *args, **kwargs):
    """Restricted open: read only from allowed roots, write only inside the task workdir."""
    if not isinstance(file, int):
        real = _real(file)
        if real:
            if _is_write(mode, None):
                if not _is_devnull(real) and not _under(real, WORKDIR):
                    BLOCKED.append(f"open-write:{real}"[:200])
                    raise PermissionError(f"SANDBOX_FS_BLOCKED: write outside workdir denied: {real}")
            elif not _is_devnull(real) and not _in_roots(real, READ_ROOTS):
                BLOCKED.append(f"open-read:{real}"[:200])
                raise PermissionError(f"SANDBOX_FS_BLOCKED: read outside allowed roots denied: {real}")
    return REAL_OPEN(file, mode, *args, **kwargs)


SAFE_BUILTINS = {
    "__import__": _safe_import,
    "open": _safe_open,
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "bytearray": bytearray,
    "bytes": bytes,
    "callable": callable,
    "chr": chr,
    "complex": complex,
    "dict": dict,
    "divmod": divmod,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "format": format,
    "frozenset": frozenset,
    "hash": hash,
    "hex": hex,
    "int": int,
    "isinstance": isinstance,
    "issubclass": issubclass,
    "iter": iter,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "next": next,
    "oct": oct,
    "ord": ord,
    "pow": pow,
    "print": print,
    "range": range,
    "repr": repr,
    "reversed": reversed,
    "round": round,
    "set": set,
    "slice": slice,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
    "True": True,
    "False": False,
    "None": None,
    "Exception": Exception,
    "ValueError": ValueError,
    "TypeError": TypeError,
    "RuntimeError": RuntimeError,
    "KeyError": KeyError,
    "IndexError": IndexError,
    "ZeroDivisionError": ZeroDivisionError,
    "ArithmeticError": ArithmeticError,
    "AssertionError": AssertionError,
    "StopIteration": StopIteration,
    "NotImplementedError": NotImplementedError,
    "NameError": NameError,
}


def _classify(exc: BaseException) -> str:
    msg = str(exc)
    if isinstance(exc, PermissionError):
        if "SANDBOX_NETWORK_BLOCKED" in msg:
            return "EXEC_NETWORK_BLOCKED"
        if "SANDBOX_SUBPROCESS_BLOCKED" in msg:
            return "EXEC_SUBPROCESS_BLOCKED"
        if "SANDBOX_FS_BLOCKED" in msg:
            return "EXEC_FS_BLOCKED"
    if isinstance(exc, ImportError):
        if "IMPORT_BLOCKED" in msg:
            return "IMPORT_BLOCKED"
        if "build123d" in msg:
            return "ENGINE_UNAVAILABLE"
        return "IMPORT_BLOCKED"
    if isinstance(exc, MemoryError):
        return "EXEC_MEMORY_LIMIT"
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == 27:  # EFBIG
        return "EXEC_FSIZE_LIMIT"
    if isinstance(exc, SyntaxError):
        return "SYNTAX_ERROR"
    return "EXEC_CRASH"


def _excerpt(exc: BaseException | None = None) -> str:
    if exc is not None:
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    else:
        tb = traceback.format_exc()
    lines = tb.rstrip().splitlines()
    return "\n".join(lines[-20:])


def main() -> int:
    global WORKDIR, READ_ROOTS
    parser = argparse.ArgumentParser()
    parser.add_argument("--workdir", required=True)
    parser.add_argument("--script", required=True)
    parser.add_argument("--params", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--formats", default="step,stl")
    parser.add_argument("--stl-tolerance", type=float, default=0.05)
    parser.add_argument("--stl-angular-tolerance", type=float, default=0.2)
    args = parser.parse_args()

    WORKDIR = os.path.realpath(args.workdir)
    os.chdir(WORKDIR)

    # Read inputs BEFORE installing the hook.
    with REAL_OPEN(args.script, "r", encoding="utf-8") as fh:
        source = fh.read()
    with REAL_OPEN(args.params, "r", encoding="utf-8") as fh:
        passed_params = json.load(fh)

    # Allowed READ roots: workdir + Python install / stdlib / site-packages + system dirs.
    roots = [WORKDIR]
    for p in sys.path:
        if p and os.path.isabs(p):
            roots.append(os.path.realpath(p))
    extra_roots = [sys.prefix, sys.base_prefix, sys.exec_prefix, "/usr", "/lib", "/lib64", "/etc", "/proc", "/sys", "/dev", "/bin", "/sbin", "/opt"]
    if os.name == "nt":
        sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
        extra_roots.extend([sysroot, os.path.join(sysroot, "System32")])
    for p in extra_roots:
        if p:
            roots.append(os.path.realpath(p))
    READ_ROOTS = list(dict.fromkeys(roots))

    sys.addaudithook(_audit_hook)

    out_path = os.path.join(WORKDIR, args.out)
    result = {
        "ok": False,
        "error_code": None,
        "message": "",
        "traceback_excerpt": "",
        "model_volume": None,
        "model_area": None,
        "model_bbox_size": None,
        "formats": [f for f in args.formats.split(",") if f],
        "blocked_events": [],
        "env_keys": sorted(os.environ.keys()),
    }

    def write_result() -> None:
        result["blocked_events"] = list(BLOCKED)
        with REAL_OPEN(out_path, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)

    try:
        ns = {"__builtins__": SAFE_BUILTINS, "__name__": "__ais_part_script__"}
        code = compile(source, "<script>", "exec")
        exec(code, ns)

        params_default = ns.get("PARAMS")
        build = ns.get("build")
        if not isinstance(params_default, dict) or not callable(build):
            result["error_code"] = "SANDBOX_STATIC_REJECTED"
            result["message"] = "script must define PARAMS dict and callable build(params)"
            write_result()
            return 0

        merged = dict(params_default)
        merged.update(passed_params or {})
        result["params_used"] = {k: merged[k] for k in sorted(merged) if isinstance(merged[k], (int, float, str))}

        shape = build(merged)
        if shape is None:
            result["error_code"] = "GEOMETRY_EMPTY"
            result["message"] = "build(params) returned None"
            write_result()
            return 0
        try:
            solids = list(shape.solids())
        except Exception:
            solids = []
        if len(solids) == 0:
            result["error_code"] = "GEOMETRY_EMPTY"
            result["message"] = "build(params) produced no solid"
            write_result()
            return 0

        result["model_volume"] = float(shape.volume)
        result["model_area"] = float(shape.area)
        bb = shape.bounding_box()
        result["model_bbox_size"] = [float(bb.size.X), float(bb.size.Y), float(bb.size.Z)]

        if "step" in result["formats"]:
            from build123d import export_step

            step_path = os.path.join(WORKDIR, "part.step")
            export_step(shape, step_path)
            if not os.path.exists(step_path) or os.path.getsize(step_path) == 0:
                result["error_code"] = "EXPORT_FAILED"
                result["message"] = "STEP export produced no file"
                write_result()
                return 0

        if "stl" in result["formats"]:
            from build123d import export_stl

            stl_path = os.path.join(WORKDIR, "part.stl")
            export_stl(shape, stl_path, tolerance=args.stl_tolerance, angular_tolerance=args.stl_angular_tolerance)
            if not os.path.exists(stl_path) or os.path.getsize(stl_path) == 0:
                result["error_code"] = "EXPORT_FAILED"
                result["message"] = "STL export produced no file"
                write_result()
                return 0

        result["ok"] = True
    except BaseException as exc:  # noqa: BLE001 - must classify everything (incl. SystemExit)
        result["ok"] = False
        result["error_code"] = _classify(exc)
        result["message"] = f"{type(exc).__name__}: {exc}"[:1000]
        result["traceback_excerpt"] = _excerpt(exc)

    write_result()
    return 0


if __name__ == "__main__":
    sys.exit(main())
