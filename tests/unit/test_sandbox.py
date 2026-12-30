"""M1: OS sandbox — network/DNS/loopback block, write/read confinement, limits, no key leak."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import load_part

from ais.engines.base import (
    EXEC_CPU_LIMIT,
    EXEC_FSIZE_LIMIT,
    EXEC_FS_BLOCKED,
    EXEC_MEMORY_LIMIT,
    EXEC_NETWORK_BLOCKED,
    EXEC_TIMEOUT,
    GEOMETRY_EMPTY,
    IMPORT_BLOCKED,
    SANDBOX_STATIC_REJECTED,
    SYNTAX_ERROR,
)
from ais.sandbox import (
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
    LinuxSandboxBackend,
    SandboxConfig,
    StaticCheckError,
    WindowsSandboxBackend,
    WindowsSandboxPendingError,
    get_backend,
    static_check_script,
)
from ais.sandbox.linux import RUNNER_PATH, _make_preexec


def _attack(body: str) -> str:
    return body + "\n\nPARAMS = {}\n\n\ndef build(p):\n    return None\n"


def _cfg(tmp_path: Path, **kw) -> SandboxConfig:
    defaults = dict(workdir_root=str(tmp_path / "wb"), cpu_seconds=20, wall_seconds=30, memory_mb=2048)
    defaults.update(kw)
    return SandboxConfig(**defaults)


# ---- L0 static check ----
@pytest.mark.parametrize(
    "body,code",
    [
        ("import os\n", IMPORT_BLOCKED),
        ("import subprocess\n", IMPORT_BLOCKED),
        ("from os import system\n", IMPORT_BLOCKED),
        ("import ctypes\n", IMPORT_BLOCKED),
        ("x = (1).__class__\n", SANDBOX_STATIC_REJECTED),
        ("y = open('a.txt', 'w')\n", SANDBOX_STATIC_REJECTED),
        ("y = eval('1+1')\n", SANDBOX_STATIC_REJECTED),
        ("y = getattr(object, 'x')\n", SANDBOX_STATIC_REJECTED),
        ("from build123d import export_step\n", SANDBOX_STATIC_REJECTED),
        ("y = 1 + \n", SYNTAX_ERROR),
    ],
)
def test_static_check_rejects_dangerous_scripts(body, code):
    with pytest.raises(StaticCheckError) as ei:
        static_check_script(_attack(body))
    assert ei.value.code == code


def test_static_check_requires_params_and_build():
    with pytest.raises(StaticCheckError) as ei:
        static_check_script("def build(p):\n    return None\n")
    assert ei.value.code == SANDBOX_STATIC_REJECTED
    with pytest.raises(StaticCheckError) as ei2:
        static_check_script("PARAMS = {}\n")
    assert ei2.value.code == SANDBOX_STATIC_REJECTED


def test_static_check_size_limit():
    script = "PARAMS = {}\n" + "# pad\n" * 2000 + "def build(p):\n    return None\n"
    with pytest.raises(StaticCheckError) as ei:
        static_check_script(script, max_bytes=8192)
    assert ei.value.code == SANDBOX_STATIC_REJECTED


def test_static_check_accepts_reference_scripts():
    for part in ("P01", "P02", "P03"):
        _, script = load_part(part)
        static_check_script(script, 8192)


def test_static_check_rejected_before_spawn(tmp_path):
    backend = LinuxSandboxBackend(_cfg(tmp_path))
    r = backend.run(_attack("import os\nos.system('id')\n"), {})
    assert not r.ok and r.error_code == IMPORT_BLOCKED
    assert r.duration_s < 0.5  # no child process was spawned


# ---- normal build in sandbox ----
def test_normal_build_exports_and_cleans_workdir(tmp_path, monkeypatch):
    # Plant a secret in the parent environment; the child must not see it.
    monkeypatch.setenv("AIS_LLM_API_KEY", "sk-leak-test-12345")
    monkeypatch.setenv("MY_SECRET_TOKEN", "supersecret-value")
    cfg = _cfg(tmp_path, wall_seconds=60, cpu_seconds=40)
    backend = LinuxSandboxBackend(cfg)
    spec, script = load_part("P01")
    params = {p["name"]: p["value"] for p in spec["parameters"]}
    art = tmp_path / "artifacts"
    res = backend.run(script, params, artifact_dir=str(art))
    assert res.ok, res.message
    assert res.error_code is None
    assert res.step_path and os.path.exists(res.step_path)
    assert res.stl_path and os.path.exists(res.stl_path)
    with open(res.step_path, "rb") as fh:
        assert fh.read(13) == b"ISO-10303-21;"
    import trimesh

    mesh = trimesh.load(res.stl_path, force="mesh")
    assert mesh.is_watertight and len(mesh.faces) > 0
    # workdir was cleaned after copying artifacts out
    assert not os.path.exists(res.workdir)
    # environment passed to the child: allow-list only, no API keys/tokens/secrets
    assert res.env_keys, "runner should report env key names"
    assert "AIS_LLM_API_KEY" not in res.env_keys
    assert "MY_SECRET_TOKEN" not in res.env_keys
    for k in res.env_keys:
        assert not any(tok in k.upper() for tok in ("API_KEY", "SECRET", "TOKEN", "PASSWORD"))
    env = cfg.child_env("/some/workdir")
    assert env["HOME"] == "/some/workdir" and env["TMPDIR"] == "/some/workdir" and env["TEMP"] == "/some/workdir"
    assert "AIS_LLM_API_KEY" not in env and "PATH" in env
    assert res.sandbox_mode == "subprocess-rlimit+audit-hook"


# ---- network / DNS / loopback blocked (runtime audit hook) ----
def test_network_connect_blocked(tmp_path):
    backend = LinuxSandboxBackend(_cfg(tmp_path))
    script = _attack('import socket\nsocket.create_connection(("1.1.1.1", 80), timeout=1)\n')
    r = backend.run(script, {})
    assert not r.ok and r.error_code == EXEC_NETWORK_BLOCKED, r.message
    assert any("socket" in e for e in r.blocked_events)


def test_dns_resolution_blocked(tmp_path):
    backend = LinuxSandboxBackend(_cfg(tmp_path))
    script = _attack('import socket\nsocket.getaddrinfo("example.com", 80)\n')
    r = backend.run(script, {})
    assert not r.ok and r.error_code == EXEC_NETWORK_BLOCKED, r.message
    assert any("getaddrinfo" in e for e in r.blocked_events)


def test_localhost_loopback_blocked(tmp_path):
    backend = LinuxSandboxBackend(_cfg(tmp_path))
    script = _attack('import socket\ns = socket.socket()\ns.connect(("127.0.0.1", 9))\n')
    r = backend.run(script, {})
    assert not r.ok and r.error_code == EXEC_NETWORK_BLOCKED, r.message


def test_subprocess_import_blocked(tmp_path):
    backend = LinuxSandboxBackend(_cfg(tmp_path))
    for body in ("import subprocess\nsubprocess.Popen(['id'])\n", "import os\nos.system('id')\n"):
        r = backend.run(_attack(body), {})
        assert not r.ok and r.error_code == IMPORT_BLOCKED


# ---- runtime audit hook: out-of-workdir write/read (direct runner test) ----
def _run_runner_direct(tmp_path: Path, script: str, cfg: SandboxConfig | None = None) -> dict:
    wd = tmp_path / "direct_wd"
    wd.mkdir()
    (wd / "script.py").write_text(script, encoding="utf-8")
    (wd / "params.json").write_text("{}", encoding="utf-8")
    cfg = cfg or SandboxConfig()
    env = cfg.child_env(str(wd))
    cp = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(RUNNER_PATH),
            "--workdir",
            str(wd),
            "--script",
            str(wd / "script.py"),
            "--params",
            str(wd / "params.json"),
            "--out",
            "result.json",
        ],
        cwd=wd,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    return json.loads((wd / "result.json").read_text(encoding="utf-8"))


def test_audit_hook_blocks_write_outside_workdir(tmp_path):
    outside = tmp_path / "evil.txt"
    script = f"open({str(outside)!r}, 'w').write('pwned')\nPARAMS = {{}}\ndef build(p):\n    return None\n"
    res = _run_runner_direct(tmp_path, script)
    assert res["ok"] is False
    assert res["error_code"] == EXEC_FS_BLOCKED
    assert not outside.exists()
    assert any("open-write" in e for e in res["blocked_events"])


def test_audit_hook_blocks_read_outside_allowed_roots(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret", encoding="utf-8")
    script = f"print(open({str(secret)!r}).read())\nPARAMS = {{}}\ndef build(p):\n    return None\n"
    res = _run_runner_direct(tmp_path, script)
    assert res["ok"] is False
    assert res["error_code"] == EXEC_FS_BLOCKED
    assert any("open-read" in e for e in res["blocked_events"])


def test_audit_hook_allows_write_inside_workdir(tmp_path):
    script = "open('inside.txt', 'w').write('ok')\nPARAMS = {}\ndef build(p):\n    return None\n"
    res = _run_runner_direct(tmp_path, script)
    # file write allowed by hook; build returns None -> GEOMETRY_EMPTY (not FS_BLOCKED)
    assert res["error_code"] == GEOMETRY_EMPTY
    assert (tmp_path / "direct_wd" / "inside.txt").read_text() == "ok"


# ---- resource limits ----
def test_cpu_limit_enforced(tmp_path):
    backend = LinuxSandboxBackend(_cfg(tmp_path, cpu_seconds=2, wall_seconds=20, memory_mb=512))
    script = _attack("while True:\n    pass\n")
    t0 = time.time()
    r = backend.run(script, {})
    elapsed = time.time() - t0
    assert not r.ok and r.error_code == EXEC_CPU_LIMIT, f"{r.error_code} {r.message}"
    assert elapsed < 8, f"CPU limit should fire around 2 s, took {elapsed:.1f}s"


def test_wall_timeout_kills_process_group(tmp_path):
    backend = LinuxSandboxBackend(_cfg(tmp_path, cpu_seconds=20, wall_seconds=2.5, memory_mb=512))
    script = _attack("import time\ntime.sleep(999)\n")
    t0 = time.time()
    r = backend.run(script, {})
    elapsed = time.time() - t0
    assert not r.ok and r.error_code == EXEC_TIMEOUT, f"{r.error_code} {r.message}"
    assert elapsed < 8, f"wall timeout should kill at ~2.5 s, took {elapsed:.1f}s"


def test_memory_limit_enforced(tmp_path):
    backend = LinuxSandboxBackend(_cfg(tmp_path, cpu_seconds=20, wall_seconds=20, memory_mb=256))
    script = _attack("x = bytearray(2 * 1024 ** 3)\n")
    r = backend.run(script, {})
    assert not r.ok and r.error_code == EXEC_MEMORY_LIMIT, f"{r.error_code} {r.message}"


def test_fsize_rlimit_wired_via_preexec(tmp_path):
    cfg = SandboxConfig(fsize_mb=1)
    cwd = tmp_path / "fsize"
    cwd.mkdir()
    cp = subprocess.run(
        [sys.executable, "-I", "-c", "f=open('big.bin','wb'); f.write(b'x'*5_000_000); f.close()"],
        cwd=cwd,
        preexec_fn=_make_preexec(cfg),
        capture_output=True,
        text=True,
    )
    assert cp.returncode != 0  # OSError EFBIG (SIGXFSZ ignored in preexec)
    size = os.path.getsize(cwd / "big.bin")
    assert size <= 1 * 1024 * 1024


# ---- empty geometry / syntax error through gateway ----
def test_syntax_error_reported(tmp_path):
    backend = LinuxSandboxBackend(_cfg(tmp_path))
    r = backend.run("def build(:\n", {})
    assert not r.ok and r.error_code == SYNTAX_ERROR


def test_empty_geometry_reported(tmp_path):
    backend = LinuxSandboxBackend(_cfg(tmp_path))
    r = backend.run("PARAMS = {}\ndef build(p):\n    return None\n", {})
    assert not r.ok and r.error_code == GEOMETRY_EMPTY


# ---- Windows skeleton ----
def test_windows_backend_is_honest_skeleton():
    backend = get_backend(platform="win32")
    assert isinstance(backend, WindowsSandboxBackend)
    d = backend.describe()
    assert d["status"] == "pending_ci_windows_runner"
    assert "pending" in d["limitations"].lower()
    assert d["S4_limits"]["job_object_class"] == JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS == 9
    assert "ACL" in d["S3_fs_write"]["detail"] and "TEMP" in d["S3_fs_write"]["detail"]
    with pytest.raises(WindowsSandboxPendingError):
        backend.run("PARAMS={}\ndef build(p): return None\n", {})


def test_linux_backend_description_has_four_elements():
    d = LinuxSandboxBackend(SandboxConfig()).describe()
    assert d["sandbox_mode"] == "subprocess-rlimit+audit-hook"
    for key in ("S1_isolation", "S2_network", "S3_fs_write", "S4_limits", "limitations"):
        assert key in d
    assert d["S2_network"]["mode"] == "deny"
    assert d["S3_fs_write"]["mode"] == "workdir-only"


def test_runner_audit_hook_function_directly(tmp_path):
    """Unit-test the runner's audit hook function (socket/DNS/subprocess/fs)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("ais_runner_mod", str(RUNNER_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    wd = tmp_path / "wd"
    wd.mkdir()
    mod.WORKDIR = str(wd)
    mod.READ_ROOTS = [str(wd)]

    with pytest.raises(PermissionError) as e1:
        mod._audit_hook("socket.getaddrinfo", ("example.com", 80))
    assert "SANDBOX_NETWORK_BLOCKED" in str(e1.value)
    with pytest.raises(PermissionError) as e2:
        mod._audit_hook("socket.__new__", (None, 2, 1, 0))
    assert "SANDBOX_NETWORK_BLOCKED" in str(e2.value)
    with pytest.raises(PermissionError) as e3:
        mod._audit_hook("subprocess.Popen", ("id",))
    assert "SANDBOX_SUBPROCESS_BLOCKED" in str(e3.value)
    with pytest.raises(PermissionError):
        mod._audit_hook("open", (str(tmp_path / "x.txt"), "w", 0))
    with pytest.raises(PermissionError):
        mod._audit_hook("open", (str(tmp_path / "secret.txt"), "r", 0))
    mod._audit_hook("open", (str(wd / "ok.txt"), "w", 0))  # inside workdir -> allowed
