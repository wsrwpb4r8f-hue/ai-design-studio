"""C5：多引擎（OpenSCAD / CadQuery 真实链路 + 诚实边界）+ Blender 真执行链路 单测。

测试诚实声明（重要）：
  * 本机（当前环境）**没有安装 Blender、OpenSCAD、CadQuery**；
  * 所有「执行链路」控制测试使用**本地临时 stub 可执行文件 / 注入 runner**，验证的是
    命令组装、最小环境变量、超时强杀进程组、输出魔数/尺寸回读校验与失败诚实报错；
    **stub 不是真实 Cycles/EEVEE 渲染成片，也不是真实 OpenSCAD/CadQuery 建模**；
  * 本机真实状态断言：``blender_not_found`` / ``openscad_not_found`` / ``cadquery_not_installed``
    （诚实 unavailable，绝不冒充已运行）；一旦所在机器真的装了 Blender/OpenSCAD，对应真机断言
    会按实际探测结果如实报告（见 :func:`test_engine_status_all_three_and_license_boundaries`）。

覆盖：
  * Blender：默认 403 / 开开关无二进制 503 / stub 成功 PNG / 超时强杀进程组 / 非零退出 /
    无输出 / 坏 PNG / 尺寸不符 / MP4 tkhd 尺寸 / PNG 帧序列 / 最小 env / 命令组装 /
    API 注入执行器 200 与失败 504 / 参数校验 422；
  * CadQuery：探测 DI（未装 / 已装 / 版本读取失败）/ 脚本生成 ast + 白名单校验 /
    参数注入防护 / unavailable 诚实脚本草案 / 注入 runner 的 STEP 回读对比成功与失配；
  * OpenSCAD：探测 DI（未装 / 已装版本解析 / 探针失败）/ .scad 生成 + 词法白名单 /
    参数与脚本注入防护 / unavailable 诚实脚本草案 / stub CLI 真子进程执行成功、超时、几何失配；
  * API：``/api/v2/engines/status``、``/script``（含 download）、``/execute``（默认 403、
    开开关未装 503、build123d 422、stub 200、注入执行器 200）；
  * 11 个受保护文件相对 C5 基线 0 字节 + ``ais/server.py`` 只增不删 ≤ +21 行（C5 3 + C6 3 + C7 3 + D2/D3/D4/D7 12）；
  * 新增/修改文件零本机绝对路径与密钥形态。
"""

from __future__ import annotations

import ast
import base64
import hashlib
import math
import os
import stat
import struct
import subprocess
import sys
import time
import zlib
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ais.config import load_settings
from ais.engines.contract import (
    BOUNDARY_EXTERNAL_CLI,
    BOUNDARY_IN_PROCESS,
    EXECUTION_ENV as ENGINES_EXECUTION_ENV,
    LICENSE_BOUNDARY_OPENSCAD,
    EngineCapability,
    EngineExecutionResult,
    minimal_subprocess_env,
    run_isolated_subprocess,
    validate_timeout as validate_engine_timeout,
)
from ais.engines.cadquery_adapter import (
    REASON_NOT_INSTALLED as CQ_NOT_INSTALLED,
    execute_cadquery,
    generate_cadquery_script,
    probe_cadquery,
    validate_cadquery_script,
)
from ais.engines.openscad_adapter import (
    REASON_NOT_FOUND as SCAD_NOT_FOUND,
    REASON_PROBE_FAILED as SCAD_PROBE_FAILED,
    REASON_VERSION_UNPARSEABLE as SCAD_VERSION_UNPARSEABLE,
    execute_openscad,
    generate_openscad_script,
    parse_openscad_version,
    probe_openscad,
    validate_scad_script,
)
from ais.engines.parametric_shapes import (
    EngineParamError,
    SHAPES,
    compare_geometry,
    expected_metrics,
    validate_shape_params,
)
from ais.engines.registry import (
    generate_engine_script,
    probe_all_engines,
    probe_build123d,
)
from ais.render.blender_export import generate_blender_script, scan_text_for_leaks
from ais.render.errors import RenderError
from ais.render.executor import (
    ERROR_BLENDER_LAUNCH_FAILED,
    ERROR_BLENDER_UNAVAILABLE,
    ERROR_RENDER_FAILED,
    ERROR_RENDER_NO_OUTPUT,
    ERROR_RENDER_OUTPUT_INVALID,
    ERROR_RENDER_TIMEOUT,
    LEGACY_RENDER_EXECUTE_ENV,
    RENDER_EXECUTE_ENV,
    build_blender_command,
    execute_blender_render,
    expected_output_plan,
    minimal_blender_env,
    parse_mp4_header,
    parse_png_header,
)
from ais.render.probe import REASON_NOT_FOUND as BLENDER_NOT_FOUND, BlenderRuntimeStatus
from ais.render.scene import make_studio_scene, make_turntable_scene
from ais.render.animation import turntable_animation
from ais.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
C5_BASE_COMMIT = "beacaefda2542b362fd84d2e9bf8f982b4c7e7ff"

# 用拼接构造禁用词，避免本测试文件自身包含这些字面量
_FORBIDDEN_TOKENS = (
    "/work" + "space",
    "." + "scratch",
    "/Us" + "ers/",
    "/ho" + "me/",
    "/ro" + "ot/",
    "s" + "k-",
    "ghp" + "_",
    "github_" + "pat_",
)

POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="stub executable relies on POSIX shebang/chmod")

_MISSING = object()


@contextmanager
def _override_state(client, **kv):
    """临时覆盖 FastAPI app.state 属性并可靠恢复（Starlette State 的 getattr/delattr 语义特殊）。"""
    state = client.app.state
    prev: dict[str, object] = {}
    for k, v in kv.items():
        prev[k] = state._state.get(k, _MISSING)
        setattr(state, k, v)
    try:
        yield
    finally:
        for k, old in prev.items():
            if old is _MISSING:
                state._state.pop(k, None)
            else:
                setattr(state, k, old)


def _pid_alive(pid: int) -> bool:
    """进程是否仍存活（容器 PID 1 可能不回收僵尸；Z 状态视为已死）。"""
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as fh:
            parts = fh.read().rsplit(")", 1)
        state = parts[1].strip().split()[0]
        return state != "Z"
    except FileNotFoundError:
        return False
    except Exception:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True


# --------------------------------------------------------------------------- #
# 通用构造器（纯 stdlib）
# --------------------------------------------------------------------------- #
def _png_bytes(width: int, height: int) -> bytes:
    def chunk(typ: bytes, data: bytes) -> bytes:
        body = typ + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes([64, 128, 255]) * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def _box(typ: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), typ) + payload


def _mp4_bytes(width: int, height: int, brand: bytes = b"isom") -> bytes:
    ftyp = _box(b"ftyp", brand + struct.pack(">I", 512) + brand + b"mp42")
    tkhd_payload = b"\x00" * 76 + struct.pack(">II", width << 16, height << 16)
    tkhd = _box(b"tkhd", tkhd_payload)
    trak = _box(b"trak", tkhd)
    moov = _box(b"moov", trak)
    return ftyp + moov


def _fake_status(executable: str, version: str = "4.2.1") -> BlenderRuntimeStatus:
    return BlenderRuntimeStatus(
        available=True, executable=executable, version=version, reasons=[], version_tuple=(4, 2, 1)
    )


def _write_executable(path: Path, source: str) -> Path:
    path.write_text(source, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


_BLENDER_STUB_HEADER = r'''#!/usr/bin/env python3
import json, os, re, struct, subprocess, sys, time, zlib

BEHAVIOR = @@BEHAVIOR@@
DIMS_OVERRIDE = @@DIMS@@


def png(w, h):
    def chunk(typ, data):
        body = typ + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes([64, 128, 255]) * w for _ in range(h))
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def box(typ, payload):
    return struct.pack(">I4s", 8 + len(payload), typ) + payload


def mp4(w, h):
    ftyp = box(b"ftyp", b"isom" + struct.pack(">I", 512) + b"isom" + b"mp42")
    tkhd = box(b"tkhd", b"\x00" * 76 + struct.pack(">II", w << 16, h << 16))
    return ftyp + box(b"moov", box(b"trak", tkhd))


def main():
    argv = sys.argv
    script = argv[argv.index("--python") + 1]
    with open(script, "r", encoding="utf-8") as fh:
        text = fh.read()
    base_dir = os.path.dirname(os.path.abspath(script))
    mode = re.search(r'^MODE = "([a-z]+)"', text, re.M).group(1)
    base = re.search(r"'output_basename': '([^']+)'", text).group(1)
    rx = int(re.search(r"'resolution_x': (\d+)", text).group(1))
    ry = int(re.search(r"'resolution_y': (\d+)", text).group(1))
    pct = int(re.search(r"'resolution_percentage': (\d+)", text).group(1))
    fs = int(re.search(r"'frame_start': (\d+)", text).group(1))
    fe = int(re.search(r"'frame_end': (\d+)", text).group(1))
    ofmt = re.search(r"'output_format': '([A-Z0-9]+)'", text).group(1)
    w = max(1, rx * pct // 100)
    h = max(1, ry * pct // 100)

    if BEHAVIOR == "envdump":
        meta = {"argv": argv, "env": {k: v for k, v in os.environ.items()}, "cwd": os.getcwd(),
                "files": sorted(os.listdir(base_dir))}
        with open(os.path.join(base_dir, "probe_meta.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
    if BEHAVIOR == "timeout":
        child = subprocess.Popen(["/bin/sleep", "30"])
        with open(os.path.join(base_dir, "grandchild.pid"), "w", encoding="utf-8") as fh:
            fh.write(str(child.pid))
        time.sleep(30)
        return 0
    if BEHAVIOR == "fail":
        sys.stderr.write("stub-blender-boom: simulated render failure\n")
        return 3
    if BEHAVIOR == "no_output":
        return 0

    ow, oh = (DIMS_OVERRIDE[0], DIMS_OVERRIDE[1]) if DIMS_OVERRIDE else (w, h)
    if mode == "preview":
        name = "%s_preview_0001.png" % base
        data = b"NOT-A-PNG-GARBAGE" if BEHAVIOR == "corrupt" else png(ow, oh)
        with open(os.path.join(base_dir, name), "wb") as fh:
            fh.write(data)
        return 0
    if ofmt == "MP4":
        data = mp4(w, h)
        with open(os.path.join(base_dir, base + ".mp4"), "wb") as fh:
            fh.write(data)
        return 0
    if ofmt == "EXR":
        for frame in range(fs, fe + 1):
            with open(os.path.join(base_dir, "%s_%04d.exr" % (base, frame)), "wb") as fh:
                fh.write(b"\x76\x2f\x31\x01" + b"\x00" * 32)
        return 0
    for frame in range(fs, fe + 1):
        data = b"NOT-A-PNG-GARBAGE" if BEHAVIOR == "corrupt" else png(ow, oh)
        with open(os.path.join(base_dir, "%s_%04d.png" % (base, frame)), "wb") as fh:
            fh.write(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _make_blender_stub(tmp_path: Path, behavior: str = "ok", dims: tuple[int, int] | None = None, name: str = "stub_blender") -> str:
    src = _BLENDER_STUB_HEADER.replace("@@BEHAVIOR@@", repr(behavior)).replace("@@DIMS@@", repr(tuple(dims) if dims else None))
    return str(_write_executable(tmp_path / name, src))


_SCAD_STUB = r'''#!/usr/bin/env python3
import os, re, struct, sys, time

BEHAVIOR = @@BEHAVIOR@@


def write_box_stl(path, L, W, H):
    x, y, z = L / 2.0, W / 2.0, H / 2.0
    v = [(-x, -y, -z), (x, -y, -z), (x, y, -z), (-x, y, -z), (-x, -y, z), (x, -y, z), (x, y, z), (-x, y, z)]
    tris = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 1, 5)]
    tris = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
            (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    with open(path, "wb") as fh:
        fh.write(b"ais-stub-openscad-stl".ljust(80, b" "))
        fh.write(struct.pack("<I", len(tris)))
        for a, b, c in tris:
            fh.write(struct.pack("<3f", 0.0, 0.0, 0.0))
            for idx in (a, b, c):
                fh.write(struct.pack("<3f", *v[idx]))
            fh.write(struct.pack("<H", 0))


def main():
    argv = sys.argv
    out_path = argv[argv.index("-o") + 1]
    scad_path = argv[-1]
    with open(scad_path, "r", encoding="utf-8") as fh:
        text = fh.read()
    vals = {k: float(v) for k, v in re.findall(r"^([A-Za-z_][A-Za-z0-9_]*) = ([0-9.]+);", text, re.M)}
    if BEHAVIOR == "sleep":
        time.sleep(30)
        return 0
    if BEHAVIOR == "fail":
        sys.stderr.write("stub-openscad-boom\n")
        return 4
    if BEHAVIOR == "no_output":
        return 0
    if BEHAVIOR == "garbage":
        with open(out_path, "wb") as fh:
            fh.write(b"this is not an stl file")
        return 0
    if BEHAVIOR == "mismatch":
        write_box_stl(out_path, 10.0, 10.0, 10.0)
        return 0
    if "plate_length" in vals:
        L, W, H = vals["plate_length"], vals["plate_width"], vals["thickness"]
    elif "radius" in vals:
        L = W = 2.0 * vals["radius"]
        H = vals["height"]
    else:
        L, W, H = vals["length"], vals["width"], vals["height"]
    write_box_stl(out_path, L, W, H)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _make_scad_stub(tmp_path: Path, behavior: str = "ok", name: str = "stub_openscad") -> str:
    src = _SCAD_STUB.replace("@@BEHAVIOR@@", repr(behavior))
    return str(_write_executable(tmp_path / name, src))


@pytest.fixture(scope="module")
def api_client(tmp_path_factory):
    root = tmp_path_factory.mktemp("ais-c5-api")
    settings = load_settings(root=root, env={})
    settings.data_dir = root / "data"
    app = create_app(settings=settings)
    return TestClient(app)


# --------------------------------------------------------------------------- #
# 1) Blender 真执行链路（stub 验证执行控制流；本机无 Blender）
# --------------------------------------------------------------------------- #
def test_blender_execute_unavailable_without_binary():
    scene = make_studio_scene("part.glb", resolution_x=64, resolution_y=64)
    unavailable = BlenderRuntimeStatus(available=False, executable=None, version=None, reasons=[BLENDER_NOT_FOUND])
    res = execute_blender_render(scene, mode="preview", status=unavailable, timeout_s=5)
    assert res.ok is False and res.executed is False and res.invoked is False
    assert res.error_code == ERROR_BLENDER_UNAVAILABLE
    assert res.reasons == [BLENDER_NOT_FOUND]
    assert res.outputs == [] and res.command == []
    d = res.to_dict()
    assert d["executed"] is False and d["has_rendered_output"] is False


def test_blender_execute_validation_errors():
    scene = make_studio_scene("part.glb", resolution_x=64, resolution_y=64)
    ok_status = _fake_status("blender")
    with pytest.raises(RenderError) as ei:
        execute_blender_render(scene, mode="bogus", status=ok_status)
    assert ei.value.code == "INVALID_MODE"
    for bad in (True, "10", float("nan"), float("inf"), 0.01, 99999):
        with pytest.raises(RenderError) as ei2:
            execute_blender_render(scene, mode="preview", status=ok_status, timeout_s=bad)
        assert ei2.value.code == "INVALID_TIMEOUT"
    with pytest.raises(RenderError) as ei3:
        execute_blender_render({"not": "a scene"}, mode="preview", status=ok_status)  # type: ignore[arg-type]
    assert ei3.value.code == "INVALID_SCENE"


def test_blender_command_assembly_and_minimal_env():
    scene = make_studio_scene("part.glb", scene_id="scene_abc", resolution_x=64, resolution_y=64)
    cmd = build_blender_command("/usr/local/bin/blender", "render_scene.py", scene, "preview")
    assert cmd[:4] == ["/usr/local/bin/blender", "--background", "--factory-startup", "--python"]
    assert cmd[4] == "render_scene.py"
    assert cmd[5] == "--"
    assert cmd[cmd.index("--ais-scene") + 1] == "scene_abc"
    assert cmd[cmd.index("--ais-mode") + 1] == "preview"

    parent = {"GEMINI_API_KEY": "secret-abc", "MEGASEEK_API_KEY": "secret-def", "HOME": "/root", "PATH": "/custom"}
    env_posix = minimal_blender_env("ais-work-x", platform_system="linux", parent_env=parent)
    assert env_posix["HOME"] == "ais-work-x"
    assert env_posix["TMPDIR"] == "ais-work-x"
    assert env_posix["PATH"] == "/usr/local/bin:/usr/bin:/bin"
    assert "GEMINI_API_KEY" not in env_posix and "MEGASEEK_API_KEY" not in env_posix
    assert "secret-abc" not in env_posix.values()
    env_win = minimal_blender_env("C:\\tmp-task", platform_system="win32", parent_env=parent)
    assert env_win["USERPROFILE"] == "C:\\tmp-task" and env_win["TEMP"] == "C:\\tmp-task"
    assert "GEMINI_API_KEY" not in env_win and env_win["SystemRoot"].lower().startswith("c:")


def test_blender_parse_headers_pure_stdlib():
    good = _png_bytes(64, 48)
    info = parse_png_header(good)
    assert info is not None and info["width"] == 64 and info["height"] == 48
    assert parse_png_header(b"not a png") is None
    assert parse_png_header(good[:20]) is None

    mp4 = _mp4_bytes(64, 48)
    mi = parse_mp4_header(mp4)
    assert mi is not None and mi["tkhd_found"] is True and mi["width"] == 64 and mi["height"] == 48
    assert parse_mp4_header(b"\x00\x00\x00\x08xxxx" + b"\x00" * 40) is None
    assert parse_mp4_header(mp4[:20]) is None
    no_tkhd = _box(b"ftyp", b"isom" + struct.pack(">I", 512) + b"isommp42") + _box(b"moov", b"")
    assert parse_mp4_header(no_tkhd)["tkhd_found"] is False


@POSIX_ONLY
def test_blender_execute_stub_preview_png_success_and_isolation(tmp_path):
    stub = _make_blender_stub(tmp_path, behavior="envdump")
    scene = make_studio_scene("part.glb", resolution_x=64, resolution_y=64, output_basename="studio_render")
    os.environ["GEMINI_API_KEY"] = "should-never-leak-into-child"
    try:
        res = execute_blender_render(
            scene,
            mode="preview",
            status=_fake_status(stub),
            timeout_s=20,
            asset_files={"part.glb": b"glTF\x02\x00\x00\x00stub"},
            keep_workdir=True,
        )
    finally:
        os.environ.pop("GEMINI_API_KEY", None)
    try:
        assert res.ok is True and res.executed is True and res.invoked is True, res.to_dict()
        assert res.error_code is None and res.returncode == 0 and res.timed_out is False
        assert len(res.outputs) == 1
        entry = res.outputs[0]
        assert entry["name"] == "studio_render_preview_0001.png"
        assert entry["kind"] == "png" and entry["magic_ok"] is True
        assert entry["width"] == 64 and entry["height"] == 64 and entry["dimensions_ok"] is True
        assert entry["sha256"] == hashlib.sha256(_png_bytes(64, 64)).hexdigest()
        assert entry["bytes"] == len(_png_bytes(64, 64))
        assert res.to_dict()["has_rendered_output"] is True
        assert "outputs_base64" not in res.to_dict()
        b64 = res.inline_base64()
        assert base64.b64decode(b64[entry["name"]]) == _png_bytes(64, 64)
        # 命令组装：--background --python <script> -- ...
        assert res.command[1] == "--background" and res.command[3] == "--python"
        assert "--" in res.command and res.command[res.command.index("--python") + 1].endswith("render_scene.py")
        # 工作目录隔离 + 最小环境变量（父进程密钥绝不透传）
        assert res.workdir is not None and os.path.isdir(res.workdir)
        meta = Path(res.workdir, "probe_meta.json").read_text(encoding="utf-8")
        import json as _json

        info = _json.loads(meta)
        assert info["cwd"] == res.workdir
        assert info["env"]["HOME"] == res.workdir and info["env"]["TMPDIR"] == res.workdir
        assert "GEMINI_API_KEY" not in info["env"]
        assert "should-never-leak-into-child" not in _json.dumps(info["env"])
        assert "assets" in info["files"]
        assert os.path.isfile(os.path.join(res.workdir, "assets", "part.glb"))
        # 脚本确实是可 ast.parse 的生成脚本
        script_text = Path(res.workdir, "render_scene.py").read_text(encoding="utf-8")
        ast.parse(script_text)
    finally:
        if res.workdir and os.path.isdir(res.workdir):
            import shutil

            shutil.rmtree(res.workdir, ignore_errors=True)


@POSIX_ONLY
def test_blender_execute_stub_timeout_kills_process_group(tmp_path):
    stub = _make_blender_stub(tmp_path, behavior="timeout")
    scene = make_studio_scene("part.glb", resolution_x=64, resolution_y=64)
    t0 = time.perf_counter()
    res = execute_blender_render(scene, mode="preview", status=_fake_status(stub), timeout_s=0.5, keep_workdir=True)
    elapsed = time.perf_counter() - t0
    try:
        assert res.ok is False and res.executed is False and res.invoked is True
        assert res.error_code == ERROR_RENDER_TIMEOUT
        assert res.timed_out is True and res.process_group_killed is True
        assert res.duration_s < 8.0 and elapsed < 12.0
        assert res.outputs == []
        pid_file = Path(res.workdir, "grandchild.pid")
        assert pid_file.is_file(), "stub did not record grandchild pid"
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # 整个进程组已被 SIGKILL：孙进程必须不再存活（短暂轮询回收僵尸）
        dead = False
        for _ in range(40):
            if not _pid_alive(grandchild_pid):
                dead = True
                break
            time.sleep(0.05)
        if not dead:
            try:
                os.kill(grandchild_pid, 9)
            except Exception:
                pass
        assert dead, f"grandchild process {grandchild_pid} survived process-group kill"
    finally:
        if res.workdir and os.path.isdir(res.workdir):
            import shutil

            shutil.rmtree(res.workdir, ignore_errors=True)


@POSIX_ONLY
def test_blender_execute_nonzero_exit_and_launch_failure(tmp_path):
    stub = _make_blender_stub(tmp_path, behavior="fail")
    scene = make_studio_scene("part.glb", resolution_x=64, resolution_y=64)
    res = execute_blender_render(scene, mode="preview", status=_fake_status(stub), timeout_s=10)
    assert res.ok is False and res.executed is False and res.invoked is True
    assert res.error_code == ERROR_RENDER_FAILED and res.returncode == 3
    assert "stub-blender-boom" in res.stderr_tail

    missing = _fake_status(str(tmp_path / "definitely-missing-blender"))
    res2 = execute_blender_render(scene, mode="preview", status=missing, timeout_s=10)
    assert res2.ok is False and res2.executed is False and res2.invoked is False
    assert res2.error_code == ERROR_BLENDER_LAUNCH_FAILED
    assert res2.reasons and res2.reasons[0].startswith("launch_failed:")


@POSIX_ONLY
def test_blender_execute_no_output_corrupt_png_and_wrong_dimensions(tmp_path):
    scene = make_studio_scene("part.glb", resolution_x=64, resolution_y=64)

    no_out = _make_blender_stub(tmp_path, behavior="no_output", name="stub_no_out")
    r1 = execute_blender_render(scene, mode="preview", status=_fake_status(no_out), timeout_s=10)
    assert r1.ok is False and r1.executed is False and r1.error_code == ERROR_RENDER_NO_OUTPUT
    assert "no_output_files_written" in r1.reasons

    corrupt = _make_blender_stub(tmp_path, behavior="corrupt", name="stub_corrupt")
    r2 = execute_blender_render(scene, mode="preview", status=_fake_status(corrupt), timeout_s=10)
    assert r2.ok is False and r2.executed is False and r2.error_code == ERROR_RENDER_OUTPUT_INVALID
    assert r2.outputs and r2.outputs[0]["magic_ok"] is False
    assert any("invalid_png_magic_or_ihdr" in x for x in r2.validation_issues)

    wrong = _make_blender_stub(tmp_path, behavior="ok", dims=(32, 32), name="stub_wrong_dims")
    r3 = execute_blender_render(scene, mode="preview", status=_fake_status(wrong), timeout_s=10)
    assert r3.ok is False and r3.executed is False and r3.error_code == ERROR_RENDER_OUTPUT_INVALID
    assert r3.outputs[0]["magic_ok"] is True and r3.outputs[0]["dimensions_ok"] is False
    assert r3.outputs[0]["width"] == 32 and r3.outputs[0]["height"] == 32
    assert any("png_dimensions_mismatch" in x for x in r3.validation_issues)


@POSIX_ONLY
def test_blender_execute_stub_render_png_sequence_and_exr_and_mp4(tmp_path):
    scene_seq = make_studio_scene(
        "part.glb", resolution_x=64, resolution_y=64, frame_start=1, frame_end=3, output_format="PNG",
        output_basename="seq_render",
    )
    stub_ok = _make_blender_stub(tmp_path, behavior="ok", name="stub_seq")
    r = execute_blender_render(scene_seq, mode="render", status=_fake_status(stub_ok), timeout_s=10)
    assert r.ok is True and r.executed is True
    assert [o["name"] for o in r.outputs] == ["seq_render_0001.png", "seq_render_0002.png", "seq_render_0003.png"]
    assert all(o["dimensions_ok"] for o in r.outputs)

    scene_exr = make_studio_scene(
        "part.glb", resolution_x=64, resolution_y=64, frame_start=1, frame_end=2, output_format="EXR",
        output_basename="exr_render",
    )
    r_exr = execute_blender_render(scene_exr, mode="render", status=_fake_status(stub_ok), timeout_s=10)
    assert r_exr.ok is True and len(r_exr.outputs) == 2
    assert all(o["kind"] == "exr" and o["magic_ok"] for o in r_exr.outputs)
    assert all(o["dimensions_parsed"] is False for o in r_exr.outputs)

    scene_mp4 = make_studio_scene(
        "part.glb", resolution_x=64, resolution_y=64, frame_start=1, frame_end=3, output_format="MP4",
        output_basename="anim_render",
    )
    r_mp4 = execute_blender_render(scene_mp4, mode="render", status=_fake_status(stub_ok), timeout_s=10)
    assert r_mp4.ok is True and r_mp4.executed is True
    assert len(r_mp4.outputs) == 1
    e = r_mp4.outputs[0]
    assert e["name"] == "anim_render.mp4" and e["kind"] == "mp4" and e["magic_ok"] is True
    assert e["width"] == 64 and e["height"] == 64 and e["dimensions_ok"] is True
    # MP4 不进 base64 内联
    assert r_mp4.inline_base64() == {}


def test_blender_expected_output_plan():
    scene = make_studio_scene("part.glb", resolution_x=128, resolution_y=96, output_basename="x")
    p = expected_output_plan(scene, "preview")
    assert p == {
        "mode": "preview", "kind": "png", "count": 1, "expected_width": 128, "expected_height": 96,
        "output_format": "PNG",
    }
    tt = make_turntable_scene("part.glb", frames=4, resolution_x=64, resolution_y=64)
    p2 = expected_output_plan(tt, "render")
    assert p2["kind"] == "mp4" and p2["count"] == 1 and p2["expected_width"] == 64


@POSIX_ONLY
def test_blender_execute_stub_render_animation_multiframe_scene(tmp_path):
    scene = make_turntable_scene(
        "part.glb", frames=4, resolution_x=64, resolution_y=64, output_format="PNG"
    )
    tracks = [turntable_animation("part_main", 4, start_frame=1)]
    stub = _make_blender_stub(tmp_path, behavior="ok", name="stub_turn")
    r = execute_blender_render(scene, tracks, mode="render", status=_fake_status(stub), timeout_s=10)
    assert r.ok is True and len(r.outputs) == 4
    assert r.outputs[0]["name"].endswith("_0001.png") and r.outputs[-1]["name"].endswith("_0004.png")


# --------------------------------------------------------------------------- #
# 2) /api/v2/render/execute（默认 403 / 无二进制 503 / 真执行成功 200 / 诚实失败）
# --------------------------------------------------------------------------- #
def test_api_render_execute_default_403_and_env_switch(api_client, monkeypatch):
    monkeypatch.delenv(RENDER_EXECUTE_ENV, raising=False)
    monkeypatch.delenv(LEGACY_RENDER_EXECUTE_ENV, raising=False)
    r = api_client.post("/api/v2/render/execute", json={"preset": "studio", "source_file": "part.glb"})
    assert r.status_code == 403, r.text
    body = r.json()
    assert body["ok"] is False and body["executed"] is False
    assert body["error"]["code"] == "RENDER_DISABLED"
    assert body["error"]["execution_switch_env"] == RENDER_EXECUTE_ENV
    st = api_client.get("/api/v2/render/status").json()
    assert st["execution_switch_env"] == RENDER_EXECUTE_ENV
    assert st["execution_switch_env_legacy"] == LEGACY_RENDER_EXECUTE_ENV
    assert st["real_execution_supported"] is True
    assert st["execution_switch_enabled"] is False and st["execution_enabled"] is False

    # 打开开关但本机没有 Blender → 503 BLENDER_UNAVAILABLE（executed=false）
    monkeypatch.setenv(RENDER_EXECUTE_ENV, "1")
    r2 = api_client.post("/api/v2/render/execute", json={"preset": "studio", "source_file": "part.glb"})
    assert r2.status_code == 503, r2.text
    b2 = r2.json()
    assert b2["ok"] is False and b2["executed"] is False and b2["has_rendered_output"] is False
    assert b2["error"]["code"] == "BLENDER_UNAVAILABLE"
    assert BLENDER_NOT_FOUND in b2["error"]["reasons"]

    # 旧环境变量名仍兼容
    monkeypatch.delenv(RENDER_EXECUTE_ENV, raising=False)
    monkeypatch.setenv(LEGACY_RENDER_EXECUTE_ENV, "1")
    r3 = api_client.post("/api/v2/render/execute", json={"preset": "studio", "source_file": "part.glb"})
    assert r3.status_code == 503
    assert api_client.get("/api/v2/render/status").json()["execution_switch_enabled"] is True


def test_api_render_execute_validation_422_when_enabled(api_client, monkeypatch):
    monkeypatch.setenv(RENDER_EXECUTE_ENV, "1")
    with _override_state(api_client, render_probe=lambda: _fake_status("blender")):
        r = api_client.post("/api/v2/render/execute", json={"preset": "nope"})
        assert r.status_code == 422, r.text
        body = r.json()
        assert body["ok"] is False and body["executed"] is False
        assert body["error"]["code"] == "INVALID_PRESET"
        r2 = api_client.post("/api/v2/render/execute")
        assert r2.status_code == 422 and r2.json()["error"]["code"] == "MISSING_REQUEST"


def test_api_render_execute_injected_success_and_honest_timeout(api_client, monkeypatch):
    monkeypatch.setenv(RENDER_EXECUTE_ENV, "1")
    calls: dict = {}

    def fake_executor(scene, tracks, *, mode, status, timeout_s=None, assets=None):
        calls.update({"mode": mode, "timeout_s": timeout_s, "assets": assets, "scene_id": scene.scene_id})
        from ais.render.executor import BlenderExecutionResult

        png = _png_bytes(64, 64)
        return BlenderExecutionResult(
            ok=True,
            executed=True,
            invoked=True,
            scene_id=scene.scene_id,
            mode=mode,
            engine=scene.render.engine,
            blender_version=status.version,
            returncode=0,
            timeout_s=10.0,
            outputs=[{"name": "studio_render_preview_0001.png", "kind": "png", "bytes": len(png),
                      "sha256": hashlib.sha256(png).hexdigest(), "magic_ok": True, "width": 64,
                      "height": 64, "dimensions_ok": True}],
            output_bytes={"studio_render_preview_0001.png": png},
        )

    def timeout_executor(scene, tracks, *, mode, status, timeout_s=None, assets=None):
        from ais.render.executor import BlenderExecutionResult

        return BlenderExecutionResult(
            ok=False, executed=False, invoked=True, error_code=ERROR_RENDER_TIMEOUT,
            message="timeout", reasons=["timeout"], timed_out=True, process_group_killed=True, timeout_s=0.5,
        )

    with _override_state(api_client, render_probe=lambda: _fake_status("blender"), render_executor=fake_executor):
        r = api_client.post(
            "/api/v2/render/execute",
            json={
                "preset": "studio",
                "source_file": "part.glb",
                "mode": "preview",
                "timeout_s": 10,
                "assets_b64": {"part.glb": base64.b64encode(b"glTF\x02\x00\x00\x00stub").decode("ascii")},
            },
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True and body["executed"] is True and body["has_rendered_output"] is True
        assert body["dry_run"] is False
        assert body["outputs"][0]["width"] == 64
        assert base64.b64decode(body["outputs_base64"]["studio_render_preview_0001.png"]) == _png_bytes(64, 64)
        assert body["outputs_base64_included"] is True
        assert calls["mode"] == "preview" and calls["timeout_s"] == 10
        assert calls["assets"] is not None and "part.glb" in calls["assets"]

        # 注入一个超时失败结果 → 504 + executed=false
        with _override_state(api_client, render_executor=timeout_executor):
            r2 = api_client.post("/api/v2/render/execute", json={"preset": "studio", "source_file": "part.glb"})
            assert r2.status_code == 504, r2.text
            b2 = r2.json()
            assert b2["ok"] is False and b2["executed"] is False and b2["has_rendered_output"] is False
            assert b2["error"]["code"] == "RENDER_TIMEOUT"
            assert b2["error"]["detail"]["timed_out"] is True


# --------------------------------------------------------------------------- #
# 3) 多引擎契约与探测
# --------------------------------------------------------------------------- #
def test_engine_status_all_three_and_license_boundaries():
    caps = probe_all_engines()
    names = [c.name for c in caps]
    assert names == ["build123d", "cadquery", "openscad"]
    by = {c.name: c for c in caps}
    b = by["build123d"]
    assert b.role == "primary" and b.available is True and b.version
    assert b.license == "Apache-2.0" and b.invocation == BOUNDARY_IN_PROCESS
    c = by["cadquery"]
    assert c.role == "secondary"
    assert c.invocation == BOUNDARY_IN_PROCESS
    assert c.license == "Apache-2.0"
    if not c.available:
        assert c.reasons == [CQ_NOT_INSTALLED] and c.version is None
    o = by["openscad"]
    assert o.role == "external_cli" and o.invocation == BOUNDARY_EXTERNAL_CLI
    assert o.license == "GPL-2.0"
    assert "GPL-2.0" in o.license_boundary and "子进程" in o.license_boundary
    assert "绝不 import" in o.license_boundary and "绝不静态/动态链接" in o.license_boundary
    assert "pyproject.toml" in o.license_boundary
    if not o.available:
        assert o.reasons == [SCAD_NOT_FOUND] and o.version is None
    for cap in caps:
        d = cap.to_dict()
        for key in ("available", "version", "license_boundary", "reasons", "capabilities", "invocation"):
            assert key in d
        assert isinstance(d["reasons"], list)


def test_probe_cadquery_injected_installed_and_missing():
    missing = probe_cadquery(finder=lambda name: None, version_getter=lambda n: "9.9.9")
    assert missing.available is False and missing.reasons == [CQ_NOT_INSTALLED] and missing.version is None
    present = probe_cadquery(finder=lambda name: object(), version_getter=lambda n: "2.4.0")
    assert present.available is True and present.version == "2.4.0" and present.reasons == []

    def boom(name):
        raise RuntimeError("metadata broken")

    degraded = probe_cadquery(finder=lambda name: object(), version_getter=boom)
    assert degraded.available is True and degraded.version == "unknown"

    def finder_boom(name):
        raise RuntimeError("spec broken")

    safe = probe_cadquery(finder=finder_boom)
    assert safe.available is False and safe.reasons == [CQ_NOT_INSTALLED]


def test_probe_openscad_injected_available_and_failures():
    def runner_ok(exe):
        return subprocess.CompletedProcess([exe, "--version"], 0, "OpenSCAD version 2021.01\n", "")

    ok = probe_openscad(which=lambda n: "/usr/bin/openscad", version_runner=runner_ok)
    assert ok.available is True and ok.version == "2021.01" and ok.executable == "/usr/bin/openscad"
    assert ok.reasons == []

    def runner_stderr(exe):
        return subprocess.CompletedProcess([exe, "--version"], 0, "", "OpenSCAD version 2025.1.2\n")

    ok2 = probe_openscad(which=lambda n: "/usr/bin/openscad", version_runner=runner_stderr)
    assert ok2.available is True and ok2.version == "2025.1.2"

    def runner_fail(exe):
        return subprocess.CompletedProcess([exe, "--version"], 1, "", "boom")

    bad = probe_openscad(which=lambda n: "/usr/bin/openscad", version_runner=runner_fail)
    assert bad.available is False and bad.reasons == [SCAD_PROBE_FAILED]

    garbage = probe_openscad(which=lambda n: "/usr/bin/openscad", version_runner=lambda exe: "hello world")
    assert garbage.available is False and garbage.reasons == [SCAD_VERSION_UNPARSEABLE]

    def runner_raise(exe):
        raise subprocess.TimeoutExpired(cmd=[exe, "--version"], timeout=10)

    timed = probe_openscad(which=lambda n: "/usr/bin/openscad", version_runner=runner_raise)
    assert timed.available is False and timed.reasons == [SCAD_PROBE_FAILED]

    none = probe_openscad(which=lambda n: None, exists_fn=lambda p: False)
    assert none.available is False and none.reasons == [SCAD_NOT_FOUND] and none.executable is None

    via_candidate = probe_openscad(
        which=lambda n: None, exists_fn=lambda p: p == "openscad-candidate",
        version_runner=runner_ok, extra_candidates=["openscad-candidate"],
    )
    assert via_candidate.available is True and via_candidate.executable == "openscad-candidate"

    assert parse_openscad_version("OpenSCAD version 2021.01") == "2021.01"
    assert parse_openscad_version("garbage") is None and parse_openscad_version(None) is None


# --------------------------------------------------------------------------- #
# 4) 参数化脚本生成 + 注入防护
# --------------------------------------------------------------------------- #
def test_validate_shape_params_defaults_ranges_and_cross_constraints():
    for shape in SHAPES:
        p = validate_shape_params(shape, None)
        assert set(p) and all(isinstance(v, float) for v in p.values())
        exp = expected_metrics(shape, p)
        assert len(exp["bbox_size_mm"]) == 3 and exp["volume_mm3"] > 0
    assert validate_shape_params("box", {"length": 10})["width"] == 60.0
    box = validate_shape_params("box", {"length": 10, "width": 20, "height": 5})
    assert box == {"length": 10.0, "width": 20.0, "height": 5.0}
    assert expected_metrics("box", box)["volume_mm3"] == pytest.approx(1000.0)
    cyl = validate_shape_params("cylinder", {"radius": 2, "height": 10})
    assert expected_metrics("cylinder", cyl)["volume_mm3"] == pytest.approx(math.pi * 4 * 10)

    for bad in (
        ("box", {"length": "10"}),
        ("box", {"length": "10; cube(999)"}),
        ("box", {"length": True}),
        ("box", {"length": float("nan")}),
        ("box", {"length": float("inf")}),
        ("box", {"length": -1}),
        ("box", {"length": 1e9}),
        ("box", {"length2": 10}),
        ("box", {"length": None}),
        ("nope", {"length": 10}),
        ("box", [10, 20, 30]),
    ):
        with pytest.raises(EngineParamError) as ei:
            validate_shape_params(*bad)
        assert ei.value.code in ("INVALID_PARAMS", "INVALID_SHAPE")
        assert ei.value.issues

    # 安装板跨参数约束
    with pytest.raises(EngineParamError) as e1:
        validate_shape_params("mounting_plate", {"hole_diameter": 40})
    assert any(i["code"] == "hole_too_large" for i in e1.value.issues)
    with pytest.raises(EngineParamError) as e2:
        validate_shape_params("mounting_plate", {"margin": 2, "hole_diameter": 10})
    assert any(i["code"] == "margin_too_small" for i in e2.value.issues)
    with pytest.raises(EngineParamError) as e3:
        validate_shape_params("mounting_plate", {"margin": 29, "hole_diameter": 6})
    assert any(i["code"] == "margin_too_large" for i in e3.value.issues)


def test_generate_openscad_script_whitelist_deterministic():
    for shape in SHAPES:
        s1 = generate_openscad_script(shape, {"length": 12.5} if shape == "box" else None)
        s2 = generate_openscad_script(shape, {"length": 12.5} if shape == "box" else None)
        assert s1 == s2 and validate_scad_script(s1) is True
    box = generate_openscad_script("box", {"length": 12.5, "width": 8, "height": 3})
    assert "length = 12.5;" in box and "cube([length, width, height], center = true);" in box
    cyl = generate_openscad_script("cylinder", {"radius": 3, "height": 9})
    assert "cylinder(h = height, r = radius, center = true, $fn = 96);" in cyl
    plate = generate_openscad_script("mounting_plate", None)
    assert "difference()" in plate and "hole_diameter / 2" in plate and "for (sx = [-1, 1], sy = [-1, 1])" in plate


def test_validate_scad_script_rejects_injection_and_unknown_identifiers():
    good = generate_openscad_script("box", None)
    assert validate_scad_script(good) is True
    tampered = [
        'include <evil.scad>\ncube([1,1,1]);',
        'use <evil.scad>\ncube([1,1,1]);',
        'import("evil.stl");',
        'cube([1,1,1]); os = 1;',
        'length = 10; system("rm -rf");',
        'length = 10; echo("x");',
        'cube([1,1,1]); // ok\n"unterminated',
        '',
    ]
    for t in tampered:
        with pytest.raises(EngineParamError) as ei:
            validate_scad_script(t)
        assert ei.value.code == "UNSAFE_SCAD_SCRIPT"

    # 参数注入在进入生成器前就被拒（字符串永远不是数字）
    with pytest.raises(EngineParamError) as ei2:
        generate_openscad_script("box", {"length": "10; include <evil.scad>"})
    assert ei2.value.code == "INVALID_PARAMS"


def test_generate_cadquery_script_ast_and_safety():
    for shape in SHAPES:
        s1 = generate_cadquery_script(shape, {"length": 12.5} if shape == "box" else None)
        s2 = generate_cadquery_script(shape, {"length": 12.5} if shape == "box" else None)
        assert s1 == s2
        ast.parse(s1)
        assert validate_cadquery_script(s1) is True
        assert "cq.exporters.export(result, step_path)" in s1
    box = generate_cadquery_script("box", {"length": 11, "width": 7, "height": 2})
    assert 'SHAPE = "box"' in box and '"length": 11.0' in box
    cyl = generate_cadquery_script("cylinder", {"radius": 4, "height": 6})
    assert 'Workplane("XY").cylinder(PARAMS["height"], PARAMS["radius"])' in cyl
    plate = generate_cadquery_script("mounting_plate", None)
    assert 'rect(length - 2.0 * margin, width - 2.0 * margin, forConstruction=True)' in plate
    assert ".hole(hole_d)" in plate

    # 篡改脚本的静态白名单校验
    bad_scripts = [
        "import subprocess\n",
        "from socket import socket\n",
        "eval('1+1')\n",
        "import os\nos.system('rm -rf x')\n",
        "__import__('os')\n",
        "x = 1\nopen('/etc/passwd')\n",
        "def broken(:\n",
        "",
    ]
    for s in bad_scripts:
        with pytest.raises(EngineParamError) as ei:
            validate_cadquery_script(s)
        assert ei.value.code == "UNSAFE_CADQUERY_SCRIPT"

    with pytest.raises(EngineParamError) as ei2:
        generate_cadquery_script("box", {"length": "10; import os"})
    assert ei2.value.code == "INVALID_PARAMS"


# --------------------------------------------------------------------------- #
# 5) CadQuery 执行：本机未装诚实 unavailable + 注入 runner 的控制链路验证
# --------------------------------------------------------------------------- #
def test_execute_cadquery_unavailable_is_honest_with_script_draft():
    cap = probe_cadquery()
    if cap.available:  # pragma: no cover - 仅在真装 CadQuery 的机器上
        pytest.skip("CadQuery is installed on this machine")
    res = execute_cadquery("box", {"length": 10, "width": 8, "height": 4})
    assert res.ok is False and res.executed is False and res.invoked is False
    assert res.status == "unavailable" and res.error_code == "ENGINE_UNAVAILABLE"
    assert res.reasons == [CQ_NOT_INSTALLED]
    assert res.script and "cadquery" in res.script
    assert res.script_sha256 == hashlib.sha256(res.script.encode("utf-8")).hexdigest()
    assert res.expected["volume_mm3"] == pytest.approx(320.0)
    d = res.to_dict()
    assert d["executed"] is False and d["status"] == "unavailable"


def _build_box_step(path: str, length: float, width: float, height: float) -> None:
    from build123d import Box, export_step

    export_step(Box(length, width, height), path)


def test_execute_cadquery_control_runner_success_and_mismatch(tmp_path):
    cap = EngineCapability(
        name="cadquery", role="secondary", available=True, version="2.4.0-test",
        license="Apache-2.0", license_boundary="test", reasons=[], capabilities={}, invocation=BOUNDARY_IN_PROCESS,
    )

    def good_runner(cmd, workdir, env, timeout):
        # 控制链路 stub：用 build123d 生成与解析期望一致的 STEP（非真实 CadQuery 执行）
        from ais.engines.contract import SubprocessOutcome

        assert cmd[0] == sys.executable and cmd[1:3] == ["-I", "-B"] and cmd[3] == "script.py"
        assert env["HOME"] == workdir and "TMPDIR" in env
        _build_box_step(os.path.join(workdir, "part.step"), 10.0, 8.0, 4.0)
        return SubprocessOutcome(launched=True, returncode=0, stdout='AIS_CADQUERY_RESULT {"shape": "box"}\n',
                                 duration_s=0.1)

    res = execute_cadquery("box", {"length": 10, "width": 8, "height": 4}, capability=cap, runner=good_runner, timeout_s=30)
    assert res.ok is True and res.executed is True and res.invoked is True
    assert res.status == "ok" and res.error_code is None
    assert res.measured["solid_count"] == 1 and res.measured["valid"] is True
    comp = res.comparison
    assert comp["bbox_max_abs_error_mm"] <= 1e-3
    assert comp["volume_rel_error"] <= 1e-6 and comp["within_tolerance"] is True
    assert res.outputs and res.outputs[0]["name"] == "part.step" and res.outputs[0]["header_ok"] is True
    assert res.engine_version == "2.4.0-test"
    assert "AIS_CADQUERY_RESULT" in res.result_line

    def mismatch_runner(cmd, workdir, env, timeout):
        from ais.engines.contract import SubprocessOutcome

        _build_box_step(os.path.join(workdir, "part.step"), 20.0, 8.0, 4.0)
        return SubprocessOutcome(launched=True, returncode=0, duration_s=0.1)

    bad = execute_cadquery("box", {"length": 10, "width": 8, "height": 4}, capability=cap, runner=mismatch_runner, timeout_s=30)
    assert bad.ok is False and bad.executed is False and bad.invoked is True
    assert bad.error_code == "ENGINE_OUTPUT_MISMATCH"
    assert bad.comparison["within_tolerance"] is False
    assert bad.comparison["bbox_max_abs_error_mm"] > 1.0


def test_execute_cadquery_control_runner_failure_modes():
    cap = EngineCapability(
        name="cadquery", role="secondary", available=True, version="2.4.0-test",
        license="Apache-2.0", license_boundary="test", reasons=[], capabilities={}, invocation=BOUNDARY_IN_PROCESS,
    )
    from ais.engines.contract import SubprocessOutcome

    def timeout_runner(cmd, workdir, env, timeout):
        return SubprocessOutcome(launched=True, returncode=None, timed_out=True, process_group_killed=True, duration_s=0.5)

    r1 = execute_cadquery("box", None, capability=cap, runner=timeout_runner, timeout_s=1)
    assert r1.ok is False and r1.executed is False and r1.error_code == "ENGINE_EXEC_TIMEOUT" and r1.timed_out is True

    def crash_runner(cmd, workdir, env, timeout):
        return SubprocessOutcome(launched=True, returncode=2, stderr="boom", duration_s=0.1)

    r2 = execute_cadquery("box", None, capability=cap, runner=crash_runner, timeout_s=1)
    assert r2.error_code == "ENGINE_EXEC_FAILED" and r2.returncode == 2 and "boom" in r2.stderr_tail

    def no_output_runner(cmd, workdir, env, timeout):
        return SubprocessOutcome(launched=True, returncode=0, duration_s=0.1)

    r3 = execute_cadquery("box", None, capability=cap, runner=no_output_runner, timeout_s=1)
    assert r3.error_code == "ENGINE_NO_OUTPUT"

    def garbage_step_runner(cmd, workdir, env, timeout):
        with open(os.path.join(workdir, "part.step"), "w", encoding="utf-8") as fh:
            fh.write("not a step file")
        return SubprocessOutcome(launched=True, returncode=0, duration_s=0.1)

    r4 = execute_cadquery("box", None, capability=cap, runner=garbage_step_runner, timeout_s=1)
    assert r4.error_code == "ENGINE_OUTPUT_INVALID"

    with pytest.raises(EngineParamError) as ei:
        execute_cadquery("box", None, capability=cap, runner=no_output_runner, timeout_s=0.001)
    assert ei.value.code == "INVALID_TIMEOUT"


# --------------------------------------------------------------------------- #
# 6) OpenSCAD 执行：本机未装诚实 unavailable + stub CLI 真子进程控制测试
# --------------------------------------------------------------------------- #
def test_execute_openscad_unavailable_is_honest_with_script_draft():
    cap = probe_openscad()
    if cap.available:  # pragma: no cover - 仅在真装 OpenSCAD 的机器上
        pytest.skip("OpenSCAD is installed on this machine")
    res = execute_openscad("mounting_plate", None)
    assert res.ok is False and res.executed is False and res.invoked is False
    assert res.status == "unavailable" and res.error_code == "ENGINE_UNAVAILABLE"
    assert res.reasons == [SCAD_NOT_FOUND]
    assert res.script and "difference()" in res.script
    assert res.expected["volume_mm3"] > 0
    assert res.to_dict()["executed"] is False


@POSIX_ONLY
def test_execute_openscad_stub_cli_success_timeout_and_mismatch(tmp_path):
    cap_ok = EngineCapability(
        name="openscad", role="external_cli", available=True, version="2021.01",
        license="GPL-2.0", license_boundary=LICENSE_BOUNDARY_OPENSCAD, reasons=[], capabilities={},
        invocation=BOUNDARY_EXTERNAL_CLI, executable=_make_scad_stub(tmp_path, "ok", "scad_ok"),
    )
    res = execute_openscad("box", {"length": 20, "width": 10, "height": 5}, capability=cap_ok, timeout_s=20)
    assert res.ok is True and res.executed is True and res.invoked is True, res.to_dict()
    assert res.command[0] == cap_ok.executable and res.command[1:3] == ["-o", "out.stl"]
    assert res.command[3] == "model.scad"
    assert res.measured["faces"] == 12 and res.measured["watertight"] is True
    assert res.measured["winding_consistent"] is True
    comp = res.comparison
    assert comp["bbox_max_abs_error_mm"] < 1e-4 and comp["volume_rel_error"] < 1e-4
    assert comp["within_tolerance"] is True
    assert res.outputs and res.outputs[0]["name"] == "out.stl" and res.outputs[0]["watertight"] is True

    cap_sleep = EngineCapability(
        name="openscad", role="external_cli", available=True, version="2021.01",
        license="GPL-2.0", license_boundary=LICENSE_BOUNDARY_OPENSCAD, reasons=[], capabilities={},
        invocation=BOUNDARY_EXTERNAL_CLI, executable=_make_scad_stub(tmp_path, "sleep", "scad_sleep"),
    )
    t0 = time.perf_counter()
    r_timeout = execute_openscad("box", None, capability=cap_sleep, timeout_s=0.5)
    assert time.perf_counter() - t0 < 10
    assert r_timeout.ok is False and r_timeout.executed is False and r_timeout.invoked is True
    assert r_timeout.error_code == "ENGINE_EXEC_TIMEOUT" and r_timeout.timed_out is True
    assert r_timeout.process_group_killed is True

    cap_mismatch = EngineCapability(
        name="openscad", role="external_cli", available=True, version="2021.01",
        license="GPL-2.0", license_boundary=LICENSE_BOUNDARY_OPENSCAD, reasons=[], capabilities={},
        invocation=BOUNDARY_EXTERNAL_CLI, executable=_make_scad_stub(tmp_path, "mismatch", "scad_mismatch"),
    )
    r_bad = execute_openscad("box", {"length": 20, "width": 10, "height": 5}, capability=cap_mismatch, timeout_s=20)
    assert r_bad.ok is False and r_bad.executed is False and r_bad.error_code == "ENGINE_OUTPUT_MISMATCH"
    assert r_bad.comparison["within_tolerance"] is False

    for behavior, code in (("fail", "ENGINE_EXEC_FAILED"), ("no_output", "ENGINE_NO_OUTPUT"),
                           ("garbage", "ENGINE_OUTPUT_INVALID")):
        cap_b = EngineCapability(
            name="openscad", role="external_cli", available=True, version="2021.01",
            license="GPL-2.0", license_boundary=LICENSE_BOUNDARY_OPENSCAD, reasons=[], capabilities={},
            invocation=BOUNDARY_EXTERNAL_CLI, executable=_make_scad_stub(tmp_path, behavior, f"scad_{behavior}"),
        )
        rb = execute_openscad("box", None, capability=cap_b, timeout_s=20)
        assert rb.ok is False and rb.executed is False and rb.error_code == code, (behavior, rb.to_dict())

    missing = EngineCapability(
        name="openscad", role="external_cli", available=True, version="2021.01",
        license="GPL-2.0", license_boundary=LICENSE_BOUNDARY_OPENSCAD, reasons=[], capabilities={},
        invocation=BOUNDARY_EXTERNAL_CLI, executable=str(tmp_path / "no_such_openscad"),
    )
    rl = execute_openscad("box", None, capability=missing, timeout_s=10)
    assert rl.error_code == "ENGINE_LAUNCH_FAILED" and rl.executed is False


def test_isolated_subprocess_runner_and_timeouts():
    assert validate_engine_timeout(None) == 60.0
    assert validate_engine_timeout(5) == 5.0
    for bad in (0, -1, True, "x", float("nan"), 99999):
        with pytest.raises(ValueError):
            validate_engine_timeout(bad)
    env = minimal_subprocess_env("wd-mock", platform_system="linux", parent_env={"SECRET_KEY": "abc"})
    assert env["HOME"] == "wd-mock" and "SECRET_KEY" not in env
    outcome = run_isolated_subprocess(
        [sys.executable, "-c", "print('hi')"], os.getcwd(), env, 10, platform_system="linux"
    )
    assert outcome.launched is True and outcome.returncode == 0 and "hi" in outcome.stdout
    missing = run_isolated_subprocess(["/no/such/binary-xyz"], os.getcwd(), env, 5, platform_system="linux")
    assert missing.launched is False and missing.launch_error


# --------------------------------------------------------------------------- #
# 7) /api/v2/engines/* 全路由
# --------------------------------------------------------------------------- #
def test_api_engines_status_reports_all_three_honestly(api_client, monkeypatch):
    monkeypatch.delenv(ENGINES_EXECUTION_ENV, raising=False)
    r = api_client.get("/api/v2/engines/status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["module"] == "multi_engine"
    assert body["engine_order"] == ["build123d", "cadquery", "openscad"] and body["count"] == 3
    eng = body["engines"]
    assert eng["build123d"]["available"] is True and eng["build123d"]["version"]
    assert eng["openscad"]["license"] == "GPL-2.0"
    assert "GPL-2.0" in eng["openscad"]["license_boundary"]
    assert eng["openscad"]["invocation"] == "isolated_external_cli"
    if not eng["cadquery"]["available"]:
        assert eng["cadquery"]["reasons"] == ["cadquery_not_installed"]
    if not eng["openscad"]["available"]:
        assert eng["openscad"]["reasons"] == ["openscad_not_found"]
    assert body["execution_switch_enabled"] is False and body["execution_enabled"] is False
    assert body["execution_switch_env"] == "AIS_ENABLE_MULTI_ENGINE_EXECUTE"
    assert body["license_policy"]["openscad"]["in_pyproject"] is False
    assert body["license_policy"]["openscad"]["imported_in_process"] is False
    assert "shapes" in body and set(body["shapes"]) == set(SHAPES)

    monkeypatch.setenv(ENGINES_EXECUTION_ENV, "1")
    st = api_client.get("/api/v2/engines/status").json()
    assert st["execution_switch_enabled"] is True
    # 本机两个次引擎都未装 → execution_enabled 仍为 false
    assert st["execution_enabled"] is False


def test_api_engines_script_generation_and_download(api_client):
    r = api_client.post("/api/v2/engines/script", json={"engine": "openscad", "shape": "box", "params": {"length": 10}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["dry_run"] is True and body["executed"] is False
    assert body["subprocess_invoked"] is False
    assert body["engine"] == "openscad" and body["language"] == "scad" and body["filename"] == "model.scad"
    assert "cube([length, width, height], center = true);" in body["script"]
    assert body["script_sha256"] == hashlib.sha256(body["script"].encode("utf-8")).hexdigest()
    assert body["expected"]["bbox_size_mm"] == [10.0, 60.0, 20.0]

    r_dl = api_client.post(
        "/api/v2/engines/script?download=1",
        json={"engine": "openscad", "shape": "mounting_plate"},
    )
    assert r_dl.status_code == 200
    assert r_dl.headers["content-type"].startswith("text/plain")
    assert r_dl.headers["x-ais-engine-executed"] == "false"
    assert r_dl.headers["x-ais-engine-subprocess"] == "false"
    assert "difference()" in r_dl.text

    r_cq = api_client.post("/api/v2/engines/script", json={"engine": "cadquery", "shape": "cylinder",
                                                           "params": {"radius": 3, "height": 7}})
    assert r_cq.status_code == 200, r_cq.text
    bc = r_cq.json()
    assert bc["language"] == "python" and bc["filename"] == "model.py" and bc["validator"] == "python_ast_whitelist"
    ast.parse(bc["script"])
    assert bc["expected"]["bbox_size_mm"] == [6.0, 6.0, 7.0]


def test_api_engines_script_errors(api_client):
    cases = [
        ({"engine": "openscad", "shape": "box", "params": {"length": "10; cube(1)"}}, "INVALID_PARAMS"),
        ({"engine": "openscad", "shape": "box", "params": {"length": True}}, "INVALID_PARAMS"),
        ({"engine": "openscad", "shape": "box", "params": {"bogus": 1}}, "INVALID_PARAMS"),
        ({"engine": "openscad", "shape": "pyramid"}, "INVALID_SHAPE"),
        ({"engine": "freecad", "shape": "box"}, "INVALID_ENGINE"),
        ({"engine": "build123d", "shape": "box"}, "ENGINE_SCRIPT_NOT_SUPPORTED"),
        ({"engine": "cadquery", "shape": "mounting_plate", "params": {"hole_diameter": 40}}, "INVALID_PARAMS"),
    ]
    for payload, code in cases:
        r = api_client.post("/api/v2/engines/script", json=payload)
        assert r.status_code == 422, (payload, r.text)
        b = r.json()
        assert b["ok"] is False and b["executed"] is False
        assert b["error"]["code"] == code, (payload, b)
        assert b["error"].get("issues")
    # 多余字段被 pydantic 拒收
    r_extra = api_client.post("/api/v2/engines/script", json={"engine": "openscad", "shape": "box", "evil": 1})
    assert r_extra.status_code == 422


def test_api_engines_execute_disabled_and_unavailable_honest(api_client, monkeypatch):
    monkeypatch.delenv(ENGINES_EXECUTION_ENV, raising=False)
    r = api_client.post("/api/v2/engines/execute", json={"engine": "openscad", "shape": "box"})
    assert r.status_code == 403, r.text
    b = r.json()
    assert b["ok"] is False and b["executed"] is False
    assert b["error"]["code"] == "ENGINE_EXECUTION_DISABLED"
    assert b["error"]["execution_switch_env"] == "AIS_ENABLE_MULTI_ENGINE_EXECUTE"
    # 无开关时连错误参数都不启动任何执行（仍 403）
    r_bad = api_client.post("/api/v2/engines/execute", json={"engine": "bogus", "shape": "bogus"})
    assert r_bad.status_code == 403

    monkeypatch.setenv(ENGINES_EXECUTION_ENV, "1")
    for engine, reason in (("openscad", "openscad_not_found"), ("cadquery", "cadquery_not_installed")):
        cap_probe = {"openscad": probe_openscad, "cadquery": probe_cadquery}[engine]()
        if cap_probe.available:  # pragma: no cover - 真装了该引擎的机器
            continue
        re_ = api_client.post("/api/v2/engines/execute", json={"engine": engine, "shape": "box"})
        assert re_.status_code == 503, re_.text
        be = re_.json()
        assert be["ok"] is False and be["executed"] is False and be["invoked"] is False
        assert be["error"]["code"] == "ENGINE_UNAVAILABLE"
        assert reason in be["error"]["reasons"]
        assert be["error"]["capability"]["available"] is False

    r123 = api_client.post("/api/v2/engines/execute", json={"engine": "build123d", "shape": "box"})
    assert r123.status_code == 422 and r123.json()["error"]["code"] == "EXECUTE_ENGINE_NOT_SUPPORTED"
    r_bad2 = api_client.post("/api/v2/engines/execute", json={"engine": "nope", "shape": "box"})
    assert r_bad2.status_code == 422 and r_bad2.json()["error"]["code"] == "INVALID_ENGINE"
    r_params = api_client.post("/api/v2/engines/execute", json={"engine": "openscad", "shape": "box",
                                                                "params": {"length": "evil"}})
    assert r_params.status_code == 422 and r_params.json()["error"]["code"] == "INVALID_PARAMS"
    r_missing = api_client.post("/api/v2/engines/execute")
    assert r_missing.status_code == 422 and r_missing.json()["error"]["code"] == "MISSING_REQUEST"


@POSIX_ONLY
def test_api_engines_execute_with_stub_openscad_available(api_client, monkeypatch, tmp_path):
    monkeypatch.setenv(ENGINES_EXECUTION_ENV, "1")
    stub = _make_scad_stub(tmp_path, "ok", "api_scad_ok")
    caps = {
        "build123d": probe_build123d(),
        "cadquery": EngineCapability(
            name="cadquery", role="secondary", available=True, version="2.4.0-api",
            license="Apache-2.0", license_boundary="test", reasons=[], capabilities={},
            invocation=BOUNDARY_IN_PROCESS,
        ),
        "openscad": EngineCapability(
            name="openscad", role="external_cli", available=True, version="2021.01",
            license="GPL-2.0", license_boundary=LICENSE_BOUNDARY_OPENSCAD, reasons=[], capabilities={},
            invocation=BOUNDARY_EXTERNAL_CLI, executable=stub,
        ),
    }

    def fake_executor(engine, shape, params, timeout_s, cap):
        return EngineExecutionResult(
            engine=engine, ok=True, status="ok", executed=True, invoked=True, shape=shape, params=params,
            engine_version=cap.version, expected=expected_metrics(shape, params),
            measured={"solid_count": 1, "valid": True, "bbox_size_mm": [10.0, 8.0, 4.0], "volume_mm3": 320.0},
            comparison={"within_tolerance": True},
            outputs=[{"name": "part.step", "kind": "step", "bytes": 123, "sha256": "0" * 64, "header_ok": True}],
            message="stub", script="import cadquery as cq\n",
        )

    with _override_state(api_client, engine_status_provider=lambda: caps):
        # status 反映注入的探测
        st = api_client.get("/api/v2/engines/status").json()
        assert st["engines"]["openscad"]["available"] is True and st["execution_enabled"] is True

        r = api_client.post(
            "/api/v2/engines/execute",
            json={"engine": "openscad", "shape": "box", "params": {"length": 20, "width": 10, "height": 5}, "timeout_s": 20},
        )
        assert r.status_code == 200, r.text
        b = r.json()
        assert b["ok"] is True and b["executed"] is True and b["dry_run"] is False
        assert b["engine"] == "openscad" and b["status"] == "ok"
        assert b["measured"]["watertight"] is True
        assert b["comparison"]["within_tolerance"] is True
        assert b["outputs"] and b["outputs"][0]["name"] == "out.stl"
        assert b["capability"]["invocation"] == "isolated_external_cli"
        assert "cube([length, width, height]" in b["script"]
        assert b["has_output"] is True

        with _override_state(api_client, engine_executor=fake_executor):
            r2 = api_client.post(
                "/api/v2/engines/execute",
                json={"engine": "cadquery", "shape": "box", "params": {"length": 10, "width": 8, "height": 4}},
            )
            assert r2.status_code == 200, r2.text
            b2 = r2.json()
            assert b2["ok"] is True and b2["executed"] is True and b2["engine"] == "cadquery"
            assert b2["engine_version"] == "2.4.0-api" and b2["outputs"][0]["name"] == "part.step"


# --------------------------------------------------------------------------- #
# 8) 既有端点不受影响 + OpenAPI 挂载
# --------------------------------------------------------------------------- #
def test_existing_endpoints_and_openapi_paths_unaffected(api_client):
    assert api_client.get("/api/health").status_code == 200
    assert api_client.get("/api/v2/render/status").json()["module"] == "render_blender"
    assert api_client.get("/api/v2/templates").status_code == 200
    schema = api_client.get("/api/openapi.json").json()
    paths = schema["paths"]
    for p in (
        "/api/v2/engines/status",
        "/api/v2/engines/script",
        "/api/v2/engines/execute",
        "/api/v2/render/execute",
        "/api/v2/render/plan",
    ):
        assert p in paths, p


# --------------------------------------------------------------------------- #
# 9) 受保护文件 0 字节 + server.py 只增不删 ≤ +21 行（C5 + C6 + C7 + D2~D7）
# --------------------------------------------------------------------------- #
def test_protected_files_zero_bytes_and_server_delta_vs_c5_base():
    protected = [
        "ais/llm/prompts.py",
        "ais/checks/assertions.py",
        "docs/schema/prompt_lock.m3_v2.json",
        "docs/schema/prompt_lock.m3_v3.json",
        "docs/schema/prompt_lock.m3_v4.json",
        ".github/workflows/ci.yml",
        "docs/schema/cloud_contract.v1.schema.json",
        "docs/schema/cloud_contract.v1_1.schema.json",
        "docs/schema/cloud_contract.v1_2.schema.json",
        "pyproject.toml",
        "ais/assembly/drawing_svg.py",
    ]
    try:
        probe = subprocess.run(
            ["git", "cat-file", "-e", C5_BASE_COMMIT + "^{commit}"],
            cwd=REPO_ROOT, capture_output=True, timeout=20,
        )
    except Exception:  # pragma: no cover - no git
        pytest.skip("git not available")
    if probe.returncode != 0:
        pytest.skip("base commit not available in this clone")
    diff = subprocess.run(
        ["git", "diff", "--numstat", C5_BASE_COMMIT, "--", *protected],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=30,
    )
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"protected files changed vs {C5_BASE_COMMIT}: {diff.stdout}"
    status = subprocess.run(
        ["git", "status", "--porcelain", "--", *protected],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=30,
    )
    assert status.returncode == 0
    dirty = [ln for ln in status.stdout.splitlines() if not ln.startswith("??")]
    assert not dirty, f"protected files touched: {dirty}"
    server_diff = subprocess.run(
        ["git", "diff", "--numstat", C5_BASE_COMMIT, "--", "ais/server.py"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=30,
    )
    assert server_diff.returncode == 0, server_diff.stderr
    assert server_diff.stdout.strip(), "ais/server.py should add the C5+C6+C7+D2~D7 mount lines (21) vs base"
    added_s, deleted_s, _rest = server_diff.stdout.strip().split("\t", 2)
    assert int(deleted_s) == 0, f"ais/server.py deleted lines: {server_diff.stdout}"
    assert int(added_s) <= 21, f"ais/server.py added more than the allowed 21 mount lines (C5 + C6 + C7 + D2~D7): {server_diff.stdout}"


def test_new_c5_files_have_no_local_paths_or_secrets():
    rel_files = [
        "ais/render/executor.py",
        "ais/render/__init__.py",
        "ais/api_render.py",
        "ais/engines/contract.py",
        "ais/engines/parametric_shapes.py",
        "ais/engines/cadquery_adapter.py",
        "ais/engines/openscad_adapter.py",
        "ais/engines/registry.py",
        "ais/engines/__init__.py",
        "ais/api_engines.py",
        "tests/unit/test_c5_multi_engine_and_blender_exec.py",
    ]
    for rel in rel_files:
        p = REPO_ROOT / rel
        assert p.is_file(), rel
        text = p.read_text(encoding="utf-8")
        for token in _FORBIDDEN_TOKENS:
            assert token not in text, f"{rel} contains forbidden token {token!r}"
        secret_hits = [
            x for x in scan_text_for_leaks(text) if x.startswith("secret_pattern") or x == "assigned_secret"
        ]
        assert secret_hits == [], (rel, secret_hits)
    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    new_line = next((ln for ln in progress if "C5" in ln and "多引擎" in ln and "Blender" in ln), "")
    assert new_line, "docs/PROGRESS.md 顶部缺少 C5 多引擎 + Blender 真执行记录行"
    for token in _FORBIDDEN_TOKENS:
        assert token not in new_line, f"PROGRESS C5 line contains forbidden token {token!r}"


def test_generate_blender_script_still_valid_for_executor(tmp_path):
    scene = make_studio_scene("part.glb", resolution_x=64, resolution_y=64)
    script = generate_blender_script(scene, None, mode="preview")
    ast.parse(script)
    assert "bpy.ops.render.render(write_still=True)" in script
    assert scan_text_for_leaks(script) == []
