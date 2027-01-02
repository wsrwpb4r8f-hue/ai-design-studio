"""C5: OpenSCAD 外部 CLI 适配器（GPL-2.0 —— 仅隔离外部子进程调用）。

许可红线（写死在代码与状态契约里）：
  * OpenSCAD 是 **GPL-2.0**。本仓库**绝不** ``import`` OpenSCAD、**绝不**静态/动态链接进主进程、
    **绝不**把任何 OpenSCAD 包写入 ``pyproject.toml``；只允许把本机已安装的 ``openscad`` CLI
    当作**外部独立进程**调用：``openscad -o out.stl in.scad``
    （独立临时工作目录 + 最小环境变量白名单 + 超时强杀整个进程组）。

探测（只读、绝不安装）：
  * ``shutil.which("openscad")``（可注入 mock）→ 找不到即 ``available=false``，
    ``reasons=["openscad_not_found"]``；找到后只跑 ``openscad --version`` 解析版本号。

脚本生成（零子进程）：
  * :func:`generate_openscad_script` 只接受**白名单形状 + 严格数值参数**，生成标准 ``.scad``
    参数化脚本（box / cylinder / mounting_plate），随后 :func:`validate_scad_script` 做
    词法白名单校验（去注释后只允许生成器用到的标识符与字符），从根上杜绝脚本注入
    （``include`` / ``use`` / ``import`` / 任意表达式均被结构化拒收）。

真实执行（仅当本机有 ``openscad`` CLI 时）：
  * :func:`execute_openscad` 隔离执行 → 产出 ``out.stl`` → **trimesh 回读**校验 STL 魔数/
    闭合性（watertight + winding consistent）/体积/包围盒 → 与解析期望对比
    （包围盒 ≤0.05 mm、体积相对误差 ≤0.5% 以容纳多面体离散化），不符诚实报错。
  * 未安装时诚实 ``status="unavailable"`` + 已校验 ``.scad`` 脚本草案，**绝不冒充已运行**。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from typing import Any

from ais.engines.contract import (
    BOUNDARY_EXTERNAL_CLI,
    DEFAULT_EXEC_TIMEOUT_S,
    HONESTY_NOTE_EXECUTE,
    HONESTY_NOTE_STATUS,
    LICENSE_BOUNDARY_OPENSCAD,
    LICENSE_OPENSCAD,
    EngineCapability,
    EngineExecutionResult,
    SubprocessOutcome,
    minimal_subprocess_env,
    run_isolated_subprocess,
    validate_timeout,
)
from ais.engines.parametric_shapes import (
    BBOX_TOL_OPENSCAD_MM,
    VOLUME_REL_TOL_OPENSCAD,
    EngineParamError,
    compare_geometry,
    expected_metrics,
    validate_shape_params,
)

ENGINE_NAME = "openscad"
REASON_NOT_FOUND = "openscad_not_found"
REASON_PROBE_FAILED = "openscad_version_probe_failed"
REASON_VERSION_UNPARSEABLE = "openscad_version_unparseable"
VERSION_TIMEOUT_SECONDS = 10.0

OPENSCAD_CAPABILITIES = {
    "step": False,
    "stl": True,
    "parametric_script": True,
    "in_process": False,
    "isolated_cli": True,
}

_VERSION_RE = re.compile(r"OpenSCAD\s+version\s+(\d+(?:\.\d+)+)", re.IGNORECASE)

# 生成器允许出现的标识符白名单（去注释后做词法校验；多一个都会拒收）
_ALLOWED_IDENTIFIERS = frozenset(
    {
        "cube",
        "cylinder",
        "difference",
        "translate",
        "for",
        "sx",
        "sy",
        "center",
        "h",
        "r",
        "fn",
        "$fn",
        "true",
        "length",
        "width",
        "height",
        "radius",
        "plate_length",
        "plate_width",
        "thickness",
        "hole_diameter",
        "margin",
    }
)
_ALLOWED_CHARS_RE = re.compile(r"^[A-Za-z0-9_$().,;=*+\-/\s\[\]{}]*$")
_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)
_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_$])(?:\d+\.\d*|\.\d+|\d+)(?![A-Za-z0-9_$])")


def _fmt_number(value: float) -> str:
    """数值字面量格式化：只输出有限十进制数，绝不输出 nan/inf/科学计数注入字符。"""
    f = float(value)
    if f != f or f in (float("inf"), float("-inf")):
        raise EngineParamError("INVALID_PARAMS", "non-finite numeric parameter rejected")
    if abs(f - round(f)) < 1e-12:
        return str(int(round(f)))
    text = f"{f:.6f}".rstrip("0").rstrip(".")
    return text


def parse_openscad_version(output: str | None) -> str | None:
    if not isinstance(output, str):
        return None
    m = _VERSION_RE.search(output)
    return m.group(1) if m else None


def _default_version_run(executable: str, timeout: float = VERSION_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [executable, "--version"],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def probe_openscad(
    *,
    which: Callable[[str], str | None] | None = None,
    exists_fn: Callable[[str], bool] | None = None,
    version_runner: Callable[[str], Any] | None = None,
    extra_candidates: tuple[str, ...] | list[str] = (),
) -> EngineCapability:
    """只读探测本机 ``openscad`` CLI（绝不安装、只跑 ``--version``）。"""
    which_fn = which if which is not None else shutil.which
    exists = exists_fn if exists_fn is not None else os.path.isfile
    exe: str | None = None
    try:
        found = which_fn("openscad")
        if isinstance(found, str) and found.strip():
            exe = found.strip()
    except Exception:
        exe = None
    if exe is None:
        for cand in extra_candidates:
            try:
                if exists(cand):
                    exe = cand
                    break
            except Exception:
                continue
    if exe is None:
        return EngineCapability(
            name=ENGINE_NAME,
            role="external_cli",
            available=False,
            version=None,
            license=LICENSE_OPENSCAD,
            license_boundary=LICENSE_BOUNDARY_OPENSCAD,
            reasons=[REASON_NOT_FOUND],
            capabilities=dict(OPENSCAD_CAPABILITIES),
            invocation=BOUNDARY_EXTERNAL_CLI,
            executable=None,
            honesty_note=HONESTY_NOTE_STATUS,
        )

    runner = version_runner if version_runner is not None else _default_version_run
    try:
        res = runner(exe)
    except Exception:
        res = None
    out_text = ""
    rc: int | None = 0
    if isinstance(res, subprocess.CompletedProcess):
        out_text = f"{res.stdout or ''}\n{res.stderr or ''}"
        rc = res.returncode
    elif isinstance(res, str):
        out_text = res
    elif res is None:
        rc = None
    else:
        out_text = str(getattr(res, "stdout", "") or "") + "\n" + str(getattr(res, "stderr", "") or "")
        rc = getattr(res, "returncode", 0)

    if rc is None or (isinstance(rc, int) and rc != 0):
        return EngineCapability(
            name=ENGINE_NAME,
            role="external_cli",
            available=False,
            version=None,
            license=LICENSE_OPENSCAD,
            license_boundary=LICENSE_BOUNDARY_OPENSCAD,
            reasons=[REASON_PROBE_FAILED],
            capabilities=dict(OPENSCAD_CAPABILITIES),
            invocation=BOUNDARY_EXTERNAL_CLI,
            executable=exe,
            honesty_note=HONESTY_NOTE_STATUS,
        )
    version = parse_openscad_version(out_text)
    if version is None:
        return EngineCapability(
            name=ENGINE_NAME,
            role="external_cli",
            available=False,
            version=None,
            license=LICENSE_OPENSCAD,
            license_boundary=LICENSE_BOUNDARY_OPENSCAD,
            reasons=[REASON_VERSION_UNPARSEABLE],
            capabilities=dict(OPENSCAD_CAPABILITIES),
            invocation=BOUNDARY_EXTERNAL_CLI,
            executable=exe,
            honesty_note=HONESTY_NOTE_STATUS,
        )
    return EngineCapability(
        name=ENGINE_NAME,
        role="external_cli",
        available=True,
        version=version,
        license=LICENSE_OPENSCAD,
        license_boundary=LICENSE_BOUNDARY_OPENSCAD,
        reasons=[],
        capabilities=dict(OPENSCAD_CAPABILITIES),
        invocation=BOUNDARY_EXTERNAL_CLI,
        executable=exe,
        honesty_note=HONESTY_NOTE_STATUS,
    )


def strip_scad_comments(script: str) -> str:
    return _COMMENT_RE.sub(" ", script)


def validate_scad_script(script: str) -> bool:
    """词法白名单校验生成的 ``.scad``：拒收 include/use/import/任意未知标识符或字符。"""
    if not isinstance(script, str) or not script.strip():
        raise EngineParamError("UNSAFE_SCAD_SCRIPT", "scad script is empty")
    stripped = strip_scad_comments(script)
    if not _ALLOWED_CHARS_RE.match(stripped):
        raise EngineParamError("UNSAFE_SCAD_SCRIPT", "scad script contains characters outside the safe whitelist")
    for ident in _IDENT_RE.findall(stripped):
        if ident not in _ALLOWED_IDENTIFIERS:
            raise EngineParamError("UNSAFE_SCAD_SCRIPT", f"unexpected identifier {ident!r} in generated scad script")
    for token in ("<", ">", '"', "'", "#", "!", "?", ":", "@", "\\", "`"):
        if token in stripped:
            raise EngineParamError("UNSAFE_SCAD_SCRIPT", f"forbidden token {token!r} in generated scad script")
    return True


def generate_openscad_script(shape: str, params: Mapping[str, Any] | None = None) -> str:
    """生成并校验标准 ``.scad`` 参数化脚本（纯字符串、零子进程、确定性）。"""
    p = validate_shape_params(shape, params)
    lines: list[str] = [
        "// AI Design Studio - C5 OpenSCAD parametric script (generated from validated numeric parameters)",
        "// Engine boundary: OpenSCAD is GPL-2.0 and is only invoked as an isolated external CLI process.",
        "// This script is generated and lexically validated; it contains no include, use or import statements.",
        f"// shape: {shape}",
    ]
    if shape == "box":
        lines += [
            f"length = {_fmt_number(p['length'])};",
            f"width = {_fmt_number(p['width'])};",
            f"height = {_fmt_number(p['height'])};",
            "",
            "cube([length, width, height], center = true);",
        ]
    elif shape == "cylinder":
        lines += [
            f"radius = {_fmt_number(p['radius'])};",
            f"height = {_fmt_number(p['height'])};",
            "",
            "cylinder(h = height, r = radius, center = true, $fn = 96);",
        ]
    elif shape == "mounting_plate":
        lines += [
            f"plate_length = {_fmt_number(p['plate_length'])};",
            f"plate_width = {_fmt_number(p['plate_width'])};",
            f"thickness = {_fmt_number(p['thickness'])};",
            f"hole_diameter = {_fmt_number(p['hole_diameter'])};",
            f"margin = {_fmt_number(p['margin'])};",
            "",
            "difference() {",
            "    cube([plate_length, plate_width, thickness], center = true);",
            "    for (sx = [-1, 1], sy = [-1, 1]) {",
            "        translate([sx * (plate_length / 2 - margin), sy * (plate_width / 2 - margin), 0])",
            "            cylinder(h = thickness + 2, r = hole_diameter / 2, center = true, $fn = 48);",
            "    }",
            "}",
        ]
    else:  # pragma: no cover - guarded by validate_shape_params
        raise EngineParamError("INVALID_SHAPE", f"unknown shape {shape!r}")
    script = "\n".join(lines) + "\n"
    validate_scad_script(script)
    return script


def execute_openscad(
    shape: str,
    params: Mapping[str, Any] | None = None,
    *,
    timeout_s: float | None = DEFAULT_EXEC_TIMEOUT_S,
    capability: EngineCapability | None = None,
    executable: str | None = None,
    runner: Callable[[list[str], str, dict[str, str], float], SubprocessOutcome] | None = None,
    workdir_root: str | None = None,
) -> EngineExecutionResult:
    """隔离执行 ``openscad -o out.stl model.scad``（仅本机有 CLI 时；未装诚实 unavailable）。"""
    normalized = validate_shape_params(shape, params)
    script = generate_openscad_script(shape, normalized)
    expected = expected_metrics(shape, normalized)
    script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
    try:
        timeout = validate_timeout(timeout_s)
    except ValueError as exc:
        raise EngineParamError("INVALID_TIMEOUT", str(exc)) from None

    cap = capability if capability is not None else probe_openscad()
    result = EngineExecutionResult(
        engine=ENGINE_NAME,
        shape=shape,
        params=normalized,
        engine_version=cap.version,
        script_sha256=script_sha,
        script=script,
        expected=expected,
        timeout_s=timeout,
        honesty_note=HONESTY_NOTE_EXECUTE,
    )

    exe = executable or cap.executable
    if not cap.available or not exe:
        result.status = "unavailable"
        result.error_code = "ENGINE_UNAVAILABLE"
        result.message = (
            "本机未找到 OpenSCAD CLI（openscad_not_found）：只返回已校验的 .scad 脚本草案，"
            "未启动任何 OpenSCAD 进程，未产生 STL 文件。"
        )
        result.reasons = list(cap.reasons) or [REASON_NOT_FOUND]
        result.honesty_note = (
            "未安装 OpenSCAD → 诚实 unavailable（executed=false）；GPL-2.0 工具仅可作外部 CLI 由用户自行安装后运行。"
        )
        return result

    workdir = tempfile.mkdtemp(prefix="ais-scad-exec-", dir=workdir_root)
    result.workdir = workdir
    try:
        scad_path = os.path.join(workdir, "model.scad")
        with open(scad_path, "w", encoding="utf-8") as fh:
            fh.write(script)
        cmd = [exe, "-o", "out.stl", "model.scad"]
        result.command = list(cmd)
        env = minimal_subprocess_env(workdir)
        if runner is not None:
            outcome = runner(cmd, workdir, env, timeout)
        else:
            outcome = run_isolated_subprocess(cmd, workdir, env, timeout)
        result.invoked = bool(outcome.launched)
        result.duration_s = float(outcome.duration_s)
        result.returncode = outcome.returncode
        result.timed_out = bool(outcome.timed_out)
        result.process_group_killed = bool(outcome.process_group_killed)
        result.stdout_tail = outcome.stdout
        result.stderr_tail = outcome.stderr

        if not outcome.launched:
            result.error_code = "ENGINE_LAUNCH_FAILED"
            result.message = f"OpenSCAD 进程无法启动：{outcome.launch_error or 'launch failed'}"
            result.reasons = ["launch_failed"]
            return result
        if outcome.timed_out:
            result.error_code = "ENGINE_EXEC_TIMEOUT"
            result.message = f"OpenSCAD 执行超时（{timeout}s），已强杀进程组。"
            result.reasons = ["timeout"]
            return result
        if outcome.returncode != 0:
            result.error_code = "ENGINE_EXEC_FAILED"
            result.message = f"OpenSCAD 执行失败，退出码 {outcome.returncode}。"
            result.reasons = [f"exit_code_{outcome.returncode}"]
            return result

        stl_path = os.path.join(workdir, "out.stl")
        if not os.path.isfile(stl_path) or os.path.getsize(stl_path) <= 0:
            result.error_code = "ENGINE_NO_OUTPUT"
            result.message = "OpenSCAD 进程正常退出但没有产出 out.stl，诚实判失败。"
            result.reasons = ["missing_out_stl"]
            return result
        try:
            import trimesh

            mesh = trimesh.load(stl_path, force="mesh")
            faces = int(len(mesh.faces))
            vertices = int(len(mesh.vertices))
            watertight = bool(mesh.is_watertight)
            winding_ok = bool(mesh.is_winding_consistent)
            volume = float(mesh.volume)
            bounds = mesh.bounds
            bbox = [float(bounds[1][i]) - float(bounds[0][i]) for i in range(3)]
        except Exception as exc:
            result.error_code = "ENGINE_OUTPUT_INVALID"
            result.message = f"out.stl 回读失败：{type(exc).__name__}"
            result.reasons = ["stl_reread_failed"]
            return result

        if faces <= 0 or volume <= 0:
            result.error_code = "ENGINE_OUTPUT_INVALID"
            result.message = "out.stl 为空网格或体积非正，诚实判失败。"
            result.reasons = ["empty_or_nonpositive_stl"]
            return result
        measured = {
            "faces": faces,
            "vertices": vertices,
            "watertight": watertight,
            "winding_consistent": winding_ok,
            "bbox_size_mm": bbox,
            "volume_mm3": volume,
        }
        comparison = compare_geometry(
            expected,
            bbox,
            volume,
            bbox_tol_mm=BBOX_TOL_OPENSCAD_MM,
            volume_rel_tol=VOLUME_REL_TOL_OPENSCAD,
        )
        comparison["watertight"] = watertight
        comparison["winding_consistent"] = winding_ok
        comparison["within_tolerance"] = bool(comparison["within_tolerance"] and watertight and winding_ok)
        result.measured = measured
        result.comparison = comparison
        stl_bytes = os.path.getsize(stl_path)
        with open(stl_path, "rb") as fh:
            stl_sha = hashlib.sha256(fh.read()).hexdigest()
        result.outputs = [
            {
                "name": "out.stl",
                "kind": "stl",
                "bytes": stl_bytes,
                "sha256": stl_sha,
                "watertight": watertight,
                "faces": faces,
            }
        ]
        if not comparison["within_tolerance"]:
            result.error_code = "ENGINE_OUTPUT_MISMATCH"
            result.message = (
                "OpenSCAD 产出的 STL 几何与解析期望不一致"
                f"（包围盒最大误差 {comparison['bbox_max_abs_error_mm']} mm，"
                f"体积相对误差 {comparison['volume_rel_error']}，watertight={watertight}）。"
            )
            result.reasons = ["geometry_mismatch"]
            return result
        result.ok = True
        result.status = "ok"
        result.executed = True
        result.message = "OpenSCAD 真执行完成：产出 out.stl 并经 trimesh 回读校验（闭合性 + 包围盒/体积）通过。"
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


__all__ = [
    "ENGINE_NAME",
    "OPENSCAD_CAPABILITIES",
    "REASON_NOT_FOUND",
    "REASON_PROBE_FAILED",
    "REASON_VERSION_UNPARSEABLE",
    "execute_openscad",
    "generate_openscad_script",
    "parse_openscad_version",
    "probe_openscad",
    "strip_scad_comments",
    "validate_scad_script",
]
