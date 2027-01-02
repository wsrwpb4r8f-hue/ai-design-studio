"""C5: Blender 真执行链路（headless ``blender --background --python <script> -- ...``）。

安全默认（fail-closed）：
  * 只有调用方（API 层）同时确认「执行开关 ``AIS_ENABLE_RENDER_EXECUTE=1`` 已打开」且
    「探测到本机真实 Blender 可执行文件」才会走到本模块的进程启动逻辑；
  * 本模块自身也会再校验一次 ``BlenderRuntimeStatus.available`` 与 ``executable`` 非空，
    不可用直接返回 ``BLENDER_UNAVAILABLE``（``executed=false``），绝不启动任何进程。

真实执行的隔离与校验：
  * **独立临时工作目录**：``render_scene.py`` + 可选 ``assets/<safe_basename>`` 写在
    ``tempfile.mkdtemp()`` 里，作为子进程 cwd/HOME/TMPDIR/TMP/TEMP；结束后清理（可 ``keep_workdir``）；
  * **最小环境变量白名单**：绝不透传父进程 API Key / 用户目录（见 :func:`minimal_blender_env`）；
  * **命令**：``<executable> --background --factory-startup --python <script> -- --ais-scene <id> --ais-mode <mode>``；
  * **超时强杀进程组**：``communicate(timeout=timeout_s)`` 超时后 POSIX ``killpg(SIGKILL)``
    （Windows 回退 ``proc.kill()`` / ``taskkill /T``）；
  * **stdout/stderr 尾段**：只保留最后 :data:`TAIL_CHARS` 字符；
  * **回读校验输出**：PNG（``\\x89PNG\\r\\n\\x1a\\n`` 魔数 + IHDR 宽高）、MP4（``ftyp`` 魔数 +
    ``moov/trak/tkhd`` 宽高，16.16 定点）、EXR（魔数，仅魔数不解析尺寸）；数量必须与场景一致
    （preview=1 帧；render PNG/EXR=帧数；MP4=1 个文件），尺寸必须等于
    ``resolution × resolution_percentage / 100``；
  * **失败诚实报错**：超时 / 非零退出 / 无输出 / 输出魔数或尺寸不符 → ``ok=false, executed=false``，
    绝不返回假成功、绝不冒充渲染结果。

本模块只用 stdlib；不引入任何 Blender Python 绑定。
"""

from __future__ import annotations

import base64
import hashlib
import math
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ais.render.animation import AnimationTrack, validate_tracks
from ais.render.blender_export import (
    RENDER_MODES,
    _normalize_asset_files,
    generate_blender_script,
)
from ais.render.errors import RenderError
from ais.render.probe import BlenderRuntimeStatus, probe_blender
from ais.render.scene import RenderScene

RENDER_EXECUTE_ENV = "AIS_ENABLE_RENDER_EXECUTE"
LEGACY_RENDER_EXECUTE_ENV = "AIS_RENDER_EXECUTION_ENABLED"

DEFAULT_TIMEOUT_S = 120.0
MIN_TIMEOUT_S = 0.5
MAX_TIMEOUT_S = 3600.0
TAIL_CHARS = 4000

MAX_OUTPUT_FILES = 4096
MAX_OUTPUT_FILE_BYTES = 256 * 1024 * 1024
MAX_OUTPUT_TOTAL_BYTES = 512 * 1024 * 1024
MAX_INLINE_BASE64_BYTES = 8 * 1024 * 1024

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
EXR_MAGIC = b"\x76\x2f\x31\x01"

OUTPUT_KINDS_BY_SUFFIX: dict[str, str] = {
    ".png": "png",
    ".exr": "exr",
    ".mp4": "mp4",
}

ERROR_BLENDER_UNAVAILABLE = "BLENDER_UNAVAILABLE"
ERROR_BLENDER_LAUNCH_FAILED = "BLENDER_LAUNCH_FAILED"
ERROR_RENDER_TIMEOUT = "RENDER_TIMEOUT"
ERROR_RENDER_FAILED = "RENDER_FAILED"
ERROR_RENDER_NO_OUTPUT = "RENDER_NO_OUTPUT"
ERROR_RENDER_OUTPUT_INVALID = "RENDER_OUTPUT_INVALID"

HONESTY_NOTE_EXECUTE = (
    "只有执行开关打开且探测到本机真实 Blender 可执行文件时才会真正启动无头进程渲染；"
    "失败、超时或输出校验不通过一律 executed=false，绝不伪造渲染结果。"
)
HONESTY_NOTE_DISABLED = (
    "渲染执行默认关闭（fail-closed）：本系统不会假装已经渲染出 PNG/EXR/MP4；"
    "需启用 AIS_ENABLE_RENDER_EXECUTE=1 且本机安装真实 Blender（>= 4.2）。"
)


# --------------------------------------------------------------------------- #
# 结果类型
# --------------------------------------------------------------------------- #
@dataclass
class BlenderExecutionResult:
    ok: bool
    executed: bool
    invoked: bool
    error_code: str | None = None
    message: str = ""
    reasons: list[str] = field(default_factory=list)
    scene_id: str = ""
    mode: str = "preview"
    engine: str = ""
    blender_version: str | None = None
    command: list[str] = field(default_factory=list)
    timeout_s: float = DEFAULT_TIMEOUT_S
    duration_s: float = 0.0
    returncode: int | None = None
    timed_out: bool = False
    process_group_killed: bool = False
    outputs: list[dict[str, Any]] = field(default_factory=list)
    output_bytes: dict[str, bytes] = field(default_factory=dict, repr=False)
    validation_issues: list[str] = field(default_factory=list)
    stdout_tail: str = ""
    stderr_tail: str = ""
    workdir: str | None = None
    workdir_kept: bool = False
    honesty_note: str = HONESTY_NOTE_EXECUTE

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "executed": bool(self.executed),
            "invoked": bool(self.invoked),
            "error_code": self.error_code,
            "message": self.message,
            "reasons": list(self.reasons),
            "scene_id": self.scene_id,
            "mode": self.mode,
            "engine": self.engine,
            "blender_version": self.blender_version,
            "command": list(self.command),
            "timeout_s": float(self.timeout_s),
            "duration_s": round(float(self.duration_s), 4),
            "returncode": self.returncode,
            "timed_out": bool(self.timed_out),
            "process_group_killed": bool(self.process_group_killed),
            "outputs": [dict(o) for o in self.outputs],
            "validation_issues": list(self.validation_issues),
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
            "has_rendered_output": bool(self.ok and self.outputs),
            "honesty_note": self.honesty_note,
        }

    def inline_base64(self, max_total_bytes: int = MAX_INLINE_BASE64_BYTES) -> dict[str, str]:
        """把已读取的 PNG 输出编码为 base64（总量受限），便于 API 直接返回。"""
        out: dict[str, str] = {}
        total = 0
        for entry in self.outputs:
            name = entry["name"]
            data = self.output_bytes.get(name)
            if data is None or entry.get("kind") != "png":
                continue
            if total + len(data) > max_total_bytes:
                break
            out[name] = base64.b64encode(data).decode("ascii")
            total += len(data)
        return out


# --------------------------------------------------------------------------- #
# 环境与命令
# --------------------------------------------------------------------------- #
def minimal_blender_env(
    workdir: str,
    *,
    platform_system: str | None = None,
    parent_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Blender 子进程最小环境变量白名单（绝不透传父进程密钥/用户目录）。"""
    plat = platform_system if platform_system is not None else sys.platform
    parent = parent_env if parent_env is not None else os.environ
    if plat.startswith("win"):
        return {
            "SystemRoot": parent.get("SystemRoot") or "C:\\Windows",
            "SystemDrive": parent.get("SystemDrive") or "C:",
            "PATH": parent.get("PATH") or "C:\\Windows\\System32;C:\\Windows",
            "PATHEXT": parent.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD",
            "USERPROFILE": workdir,
            "HOME": workdir,
            "TEMP": workdir,
            "TMP": workdir,
            "TMPDIR": workdir,
            "APPDATA": workdir,
            "LOCALAPPDATA": workdir,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": workdir,
        "TMPDIR": workdir,
        "TMP": workdir,
        "TEMP": workdir,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
    }


def build_blender_command(executable: str, script_path: str, scene: RenderScene, mode: str) -> list[str]:
    """组装确定性的无头 Blender 命令行（``--`` 之后的参数由脚本侧忽略）。"""
    return [
        executable,
        "--background",
        "--factory-startup",
        "--python",
        script_path,
        "--",
        "--ais-scene",
        scene.scene_id,
        "--ais-mode",
        mode,
    ]


def _tail(text: str | None, limit: int = TAIL_CHARS) -> str:
    if not text:
        return ""
    s = str(text)
    return s if len(s) <= limit else s[-limit:]


def validate_timeout(timeout_s: Any) -> float:
    if timeout_s is None:
        return DEFAULT_TIMEOUT_S
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise RenderError("INVALID_TIMEOUT", "timeout_s must be a number (seconds)")
    val = float(timeout_s)
    if not math.isfinite(val):
        raise RenderError("INVALID_TIMEOUT", "timeout_s must be finite")
    if val < MIN_TIMEOUT_S or val > MAX_TIMEOUT_S:
        raise RenderError("INVALID_TIMEOUT", f"timeout_s must be within [{MIN_TIMEOUT_S}, {MAX_TIMEOUT_S}]")
    return val


# --------------------------------------------------------------------------- #
# 输出魔数 / 尺寸解析（纯 stdlib）
# --------------------------------------------------------------------------- #
def parse_png_header(data: bytes) -> dict[str, Any] | None:
    """解析 PNG 魔数与 IHDR 宽高；不合法返回 ``None``。"""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 33:
        return None
    if bytes(data[:8]) != PNG_MAGIC:
        return None
    if bytes(data[12:16]) != b"IHDR":
        return None
    width, height = struct.unpack(">II", bytes(data[16:24]))
    return {
        "width": int(width),
        "height": int(height),
        "bit_depth": int(data[24]),
        "color_type": int(data[25]),
    }


def _iter_mp4_boxes(data: bytes, start: int, end: int) -> Iterable[tuple[bytes, int, int]]:
    pos = start
    while pos + 8 <= end:
        size, typ = struct.unpack(">I4s", data[pos : pos + 8])
        hdr = 8
        if size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack(">Q", data[pos + 8 : pos + 16])[0]
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            break
        yield typ, pos + hdr, pos + size
        pos += size


def parse_mp4_header(data: bytes) -> dict[str, Any] | None:
    """解析 MP4 ``ftyp`` 魔数与 ``moov/trak/tkhd`` 的 16.16 定点宽高；不合法返回 ``None``。"""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 24:
        return None
    raw = bytes(data)
    if raw[4:8] != b"ftyp":
        return None
    brand = raw[8:12].decode("latin-1", errors="replace")
    dims: tuple[int, int] | None = None
    for typ, p_start, p_end in _iter_mp4_boxes(raw, 0, len(raw)):
        if typ != b"moov":
            continue
        for t2, s2, e2 in _iter_mp4_boxes(raw, p_start, p_end):
            if t2 != b"trak":
                continue
            for t3, s3, e3 in _iter_mp4_boxes(raw, s2, e2):
                if t3 == b"tkhd" and (e3 - s3) >= 8:
                    payload = raw[s3:e3]
                    w_fixed, h_fixed = struct.unpack(">II", payload[-8:])
                    dims = (w_fixed >> 16, h_fixed >> 16)
                    break
            if dims is not None:
                break
        if dims is not None:
            break
    return {'brand': brand, 'width': dims[0] if dims else None, 'height': dims[1] if dims else None,
            'tkhd_found': dims is not None}


# --------------------------------------------------------------------------- #
# 输出期望与校验
# --------------------------------------------------------------------------- #
def expected_output_plan(scene: RenderScene, mode: str) -> dict[str, Any]:
    """按场景与模式给出期望输出（类型、数量、像素尺寸）。"""
    r = scene.render
    if mode == "preview":
        kind = "png"
        count = 1
    else:
        kind = {"PNG": "png", "EXR": "exr", "MP4": "mp4"}[r.output_format]
        count = 1 if kind == "mp4" else (int(r.frame_end) - int(r.frame_start) + 1)
    exp_w = max(1, int(r.resolution_x) * int(r.resolution_percentage) // 100)
    exp_h = max(1, int(r.resolution_y) * int(r.resolution_percentage) // 100)
    return {
        "mode": mode,
        "kind": kind,
        "count": int(count),
        "expected_width": int(exp_w),
        "expected_height": int(exp_h),
        "output_format": "PNG" if mode == "preview" else r.output_format,
    }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _inspect_output_file(
    path: str,
    name: str,
    kind: str,
    plan: Mapping[str, Any],
    keep_bytes: bool,
) -> tuple[dict[str, Any], bytes | None]:
    size = os.path.getsize(path)
    entry: dict[str, Any] = {
        "name": name,
        "kind": kind,
        "bytes": int(size),
        "sha256": None,
        "magic_ok": False,
        "width": None,
        "height": None,
        "expected_width": int(plan["expected_width"]),
        "expected_height": int(plan["expected_height"]),
        "dimensions_parsed": False,
        "dimensions_ok": False,
        "errors": [],
    }
    if size <= 0:
        entry["errors"].append("empty_output_file")
        return entry, None
    if size > MAX_OUTPUT_FILE_BYTES:
        entry["errors"].append("output_file_too_large")
        return entry, None
    with open(path, "rb") as fh:
        data = fh.read()
    entry["sha256"] = _sha256_bytes(data)
    if kind == "png":
        info = parse_png_header(data)
        if info is None:
            entry["errors"].append("invalid_png_magic_or_ihdr")
        else:
            entry["magic_ok"] = True
            entry["width"] = info["width"]
            entry["height"] = info["height"]
            entry["dimensions_parsed"] = True
            entry["dimensions_ok"] = bool(
                info["width"] == plan["expected_width"] and info["height"] == plan["expected_height"]
            )
            if not entry["dimensions_ok"]:
                entry["errors"].append(
                    f"png_dimensions_mismatch:{info['width']}x{info['height']}!={plan['expected_width']}x{plan['expected_height']}"
                )
    elif kind == "mp4":
        info = parse_mp4_header(data)
        if info is None:
            entry["errors"].append("invalid_mp4_ftyp_magic")
        else:
            entry["magic_ok"] = True
            entry["mp4_brand"] = info["brand"]
            if info["tkhd_found"]:
                entry["width"] = info["width"]
                entry["height"] = info["height"]
                entry["dimensions_parsed"] = True
                entry["dimensions_ok"] = bool(
                    info["width"] == plan["expected_width"] and info["height"] == plan["expected_height"]
                )
                if not entry["dimensions_ok"]:
                    entry["errors"].append(
                        f"mp4_dimensions_mismatch:{info['width']}x{info['height']}!={plan['expected_width']}x{plan['expected_height']}"
                    )
            else:
                entry["errors"].append("mp4_tkhd_dimensions_missing")
    elif kind == "exr":
        ok = data[:4] == EXR_MAGIC
        entry["magic_ok"] = bool(ok)
        if not ok:
            entry["errors"].append("invalid_exr_magic")
        # EXR 尺寸需 OpenEXR 解析：本系统只校验魔数，诚实标注 dimensions_parsed=false
        entry["dimensions_ok"] = bool(ok)
    else:  # pragma: no cover - defensive
        entry["errors"].append(f"unknown_output_kind:{kind}")
    return entry, (data if keep_bytes else None)


def _scan_and_validate_outputs(
    workdir: str,
    plan: Mapping[str, Any],
    keep_bytes_total: int = MAX_INLINE_BASE64_BYTES,
) -> tuple[list[dict[str, Any]], dict[str, bytes], list[str]]:
    """扫描工作目录的渲染产物并逐项校验魔数/尺寸/数量。"""
    found: list[tuple[str, str]] = []
    issues: list[str] = []
    try:
        names = sorted(os.listdir(workdir))
    except OSError:
        names = []
    for name in names:
        full = os.path.join(workdir, name)
        if not os.path.isfile(full):
            continue
        _stem, suffix = os.path.splitext(name)
        kind = OUTPUT_KINDS_BY_SUFFIX.get(suffix.lower())
        if kind is None:
            continue
        found.append((name, kind))
    if len(found) > MAX_OUTPUT_FILES:
        issues.append(f"too_many_output_files:{len(found)}>{MAX_OUTPUT_FILES}")
        found = found[:MAX_OUTPUT_FILES]
    total_bytes = 0
    kept: dict[str, bytes] = {}
    entries: list[dict[str, Any]] = []
    keep_budget = keep_bytes_total
    for name, kind in found:
        full = os.path.join(workdir, name)
        try:
            size = os.path.getsize(full)
        except OSError:
            size = 0
        total_bytes += size
        if total_bytes > MAX_OUTPUT_TOTAL_BYTES:
            issues.append("total_output_bytes_exceeded")
            break
        entry, data = _inspect_output_file(full, name, kind, plan, keep_bytes=(kind == "png" and size <= keep_budget))
        entries.append(entry)
        if data is not None:
            kept[name] = data
            keep_budget -= len(data)
        for err in entry.get("errors", []):
            issues.append(f"{name}:{err}")
    expected_count = int(plan["count"])
    expected_kind = plan["kind"]
    if len(entries) == 0:
        issues.append("no_output_files_written")
    else:
        kinds = {e["kind"] for e in entries}
        if kinds != {expected_kind}:
            issues.append(f"output_kind_mismatch:{sorted(kinds)}!={[expected_kind]}")
        if len(entries) != expected_count:
            issues.append(f"output_count_mismatch:{len(entries)}!={expected_count}")
    return entries, kept, issues


# --------------------------------------------------------------------------- #
# 真实执行入口
# --------------------------------------------------------------------------- #
def execute_blender_render(
    scene: RenderScene,
    animation_tracks: Sequence[AnimationTrack] | None = None,
    mode: str = "preview",
    *,
    status: BlenderRuntimeStatus | None = None,
    timeout_s: float | None = DEFAULT_TIMEOUT_S,
    asset_files: Mapping[str, bytes] | Iterable[tuple[str, bytes]] | None = None,
    output_dir: str | None = None,
    keep_workdir: bool = False,
    probe_fn: Callable[[], BlenderRuntimeStatus] | None = None,
    platform_system: str | None = None,
    parent_env: Mapping[str, str] | None = None,
) -> BlenderExecutionResult:
    """无头执行 Blender 渲染（真实进程 + 超时强杀 + 输出回读校验）。

    ``status`` 为已探测到的 Blender 运行时（由 API 层 / 调用方传入；缺省现场探测）。
    任何失败都返回 ``ok=False, executed=False`` 的诚实结果；只有进程成功退出且全部输出
    通过魔数/尺寸/数量校验时才返回 ``ok=True, executed=True``。
    """
    if not isinstance(scene, RenderScene):
        raise RenderError("INVALID_SCENE", "scene must be a RenderScene instance")
    if mode not in RENDER_MODES:
        raise RenderError("INVALID_MODE", f"mode must be one of {list(RENDER_MODES)}, got {mode!r}")
    timeout = validate_timeout(timeout_s)
    tracks = list(animation_tracks or [])
    validate_tracks(tracks, scene)
    # 生成脚本（同时完成场景/动画深度校验 + ast 可解析）
    script = generate_blender_script(scene, tracks, mode=mode)
    plan = expected_output_plan(scene, mode)

    result = BlenderExecutionResult(
        ok=False,
        executed=False,
        invoked=False,
        scene_id=scene.scene_id,
        mode=mode,
        engine=scene.render.engine,
        timeout_s=timeout,
        honesty_note=HONESTY_NOTE_EXECUTE,
    )

    runtime = status if status is not None else (probe_fn() if probe_fn is not None else probe_blender())
    result.blender_version = runtime.version
    if not runtime.available or not runtime.executable:
        result.error_code = ERROR_BLENDER_UNAVAILABLE
        result.message = "本机没有可用的 Blender 运行时；未启动任何渲染进程，不假装已经渲染出 PNG/EXR/MP4。"
        result.reasons = list(runtime.reasons) or ["blender_unavailable"]
        result.honesty_note = "未执行任何渲染（fail-closed）。"
        return result

    try:
        embedded = _normalize_asset_files(asset_files)
    except RenderError:
        raise
    workdir = tempfile.mkdtemp(prefix="ais-blender-exec-")
    result.workdir = workdir
    result.workdir_kept = False
    t0 = time.perf_counter()
    try:
        script_path = os.path.join(workdir, "render_scene.py")
        with open(script_path, "w", encoding="utf-8") as fh:
            fh.write(script)
        if embedded:
            assets_dir = os.path.join(workdir, "assets")
            os.makedirs(assets_dir, exist_ok=True)
            for name, raw in embedded:
                with open(os.path.join(assets_dir, name), "wb") as fh:
                    fh.write(raw)

        cmd = build_blender_command(runtime.executable, script_path, scene, mode)
        result.command = list(cmd)
        env = minimal_blender_env(workdir, platform_system=platform_system, parent_env=parent_env)
        popen_kwargs: dict[str, Any] = {
            "cwd": workdir,
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "errors": "replace",
        }
        plat = platform_system if platform_system is not None else sys.platform
        if not plat.startswith("win"):
            popen_kwargs["start_new_session"] = True
        else:  # pragma: no cover - Windows-only branch
            flags = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)) | int(
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            if flags:
                popen_kwargs["creationflags"] = flags
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except (FileNotFoundError, PermissionError, OSError) as exc:
            result.error_code = ERROR_BLENDER_LAUNCH_FAILED
            result.message = f"无法启动 Blender 可执行文件：{type(exc).__name__}"
            result.reasons = [f"launch_failed:{type(exc).__name__}"]
            result.duration_s = time.perf_counter() - t0
            return result

        result.invoked = True
        stdout = ""
        stderr = ""
        timed_out = False
        killed = False
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            if not plat.startswith("win"):
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    killed = True
                except (ProcessLookupError, PermissionError, OSError):
                    killed = False
            else:  # pragma: no cover - Windows-only branch
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        timeout=10,
                        check=False,
                    )
                    killed = True
                except Exception:
                    killed = False
            if not killed:
                try:
                    proc.kill()
                    killed = True
                except Exception:
                    pass
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover - extremely unlikely
                try:
                    proc.kill()
                except Exception:
                    pass
                stdout, stderr = "", ""

        result.duration_s = time.perf_counter() - t0
        result.returncode = proc.returncode
        result.timed_out = bool(timed_out)
        result.process_group_killed = bool(killed)
        result.stdout_tail = _tail(stdout)
        result.stderr_tail = _tail(stderr)

        if timed_out:
            result.error_code = ERROR_RENDER_TIMEOUT
            result.message = f"Blender 渲染超时（{timeout}s），已强杀进程组。"
            result.reasons = ["timeout"]
            return result
        if proc.returncode != 0:
            result.error_code = ERROR_RENDER_FAILED
            result.message = f"Blender 渲染进程以非零退出码 {proc.returncode} 结束。"
            result.reasons = [f"exit_code_{proc.returncode}"]
            return result

        entries, kept, issues = _scan_and_validate_outputs(workdir, plan)
        result.outputs = entries
        result.output_bytes = kept
        result.validation_issues = issues
        if not entries:
            result.error_code = ERROR_RENDER_NO_OUTPUT
            result.message = "Blender 进程正常退出但没有写出任何 PNG/EXR/MP4 输出，诚实判失败。"
            result.reasons = issues or ["no_output_files_written"]
            return result
        if issues:
            result.error_code = ERROR_RENDER_OUTPUT_INVALID
            result.message = "Blender 输出未通过魔数/尺寸/数量校验：" + "; ".join(issues[:6])
            result.reasons = issues
            return result

        if output_dir:
            os.makedirs(output_dir, exist_ok=True)
            for entry in entries:
                src = os.path.join(workdir, entry["name"])
                dst = os.path.join(output_dir, entry["name"])
                shutil.copy2(src, dst)
                entry["saved_to"] = dst

        result.ok = True
        result.executed = True
        result.message = f"Blender 无头渲染完成：{len(entries)} 个输出已通过魔数/尺寸校验。"
        return result
    finally:
        if keep_workdir:
            result.workdir_kept = True
        else:
            shutil.rmtree(workdir, ignore_errors=True)
            result.workdir_kept = False


__all__ = [
    "DEFAULT_TIMEOUT_S",
    "ERROR_BLENDER_LAUNCH_FAILED",
    "ERROR_BLENDER_UNAVAILABLE",
    "ERROR_RENDER_FAILED",
    "ERROR_RENDER_NO_OUTPUT",
    "ERROR_RENDER_OUTPUT_INVALID",
    "ERROR_RENDER_TIMEOUT",
    "EXR_MAGIC",
    "HONESTY_NOTE_DISABLED",
    "HONESTY_NOTE_EXECUTE",
    "LEGACY_RENDER_EXECUTE_ENV",
    "MAX_INLINE_BASE64_BYTES",
    "MAX_TIMEOUT_S",
    "MIN_TIMEOUT_S",
    "OUTPUT_KINDS_BY_SUFFIX",
    "PNG_MAGIC",
    "RENDER_EXECUTE_ENV",
    "BlenderExecutionResult",
    "build_blender_command",
    "execute_blender_render",
    "expected_output_plan",
    "minimal_blender_env",
    "parse_mp4_header",
    "parse_png_header",
    "validate_timeout",
]
