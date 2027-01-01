"""Windows sandbox backend tests.

Two layers:

1. **Portable** (runs on Linux CI too):
   - platform dispatch: ``get_sandbox_backend(platform="win32")`` -> Windows
     backend; on a simulated ``win32`` platform importing ``ais.sandbox`` never
     imports ``ais.sandbox.linux`` or ``resource``;
   - minimal allow-listed Windows child environment (no API keys / parent env;
     HOME/USERPROFILE/APPDATA/LOCALAPPDATA/TMP/TEMP/TMPDIR -> workdir);
   - Job Object structure (``JOBOBJECT_EXTENDED_LIMIT_INFORMATION`` class 9,
     KILL_ON_JOB_CLOSE | PROCESS_MEMORY | ACTIVE_PROCESS=1 | JOB_TIME) and the
     attach/terminate/close logic driven by a fake kernel32 API (including all
     failure paths — recorded, never raised);
   - the full Windows backend orchestration through a REAL isolated subprocess
     (``python -I -B runner.py``, audit hook, static check, timeout kill,
     SandboxResult contract) using ``platform="win32"`` on a POSIX host; the
     Job Object is then honestly recorded as not attached.

2. **Native Windows** (``skipif(sys.platform != "win32")``):
   - real Job Object attached + limits;
   - memory / timeout enforcement through the real job;
   - real build123d modeling: mounting plate P01, bracket P02 and a parameter
     edit (``hole_d`` 6 -> 8 mm) through ``run_part`` / ``recompute_with_edits``
     with STEP/STL export and C1–C5 gates at 0.01 mm.

NOTE: the existing GitHub Actions Windows job (``.github/workflows/ci.yml``,
a red-line file that must not be edited) only runs
``scripts/spike_windows_appcontainer.py`` — it does NOT invoke pytest — so the
native tests below only run when pytest itself is executed on Windows.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import load_part

from ais.engines.base import (
    ENGINE_UNAVAILABLE,
    EXEC_CRASH,
    EXEC_NETWORK_BLOCKED,
    EXEC_TIMEOUT,
    GEOMETRY_EMPTY,
    IMPORT_BLOCKED,
    SYNTAX_ERROR,
)
from ais.sandbox import (
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
    LinuxSandboxBackend,
    SandboxConfig,
    SandboxResult,
    WindowsSandboxBackend,
    get_sandbox_backend,
)
from ais.sandbox import windows as win

WIN_ONLY = pytest.mark.skipif(
    sys.platform != "win32",
    reason="real Windows runner only (requires win32 Job Object + Windows Python); CI Windows job runs only the spike script",
)


def _attack(body: str) -> str:
    return body + "\n\nPARAMS = {}\n\n\ndef build(p):\n    return None\n"


def _cfg(tmp_path: Path, **kw) -> SandboxConfig:
    defaults = dict(workdir_root=str(tmp_path / "wb"), cpu_seconds=20, wall_seconds=30, memory_mb=512)
    defaults.update(kw)
    return SandboxConfig(**defaults)


def _win_backend(tmp_path: Path, **kw) -> WindowsSandboxBackend:
    # platform="win32" on a POSIX test host exercises the Windows orchestration
    # (on native Windows it is simply the real thing).
    return WindowsSandboxBackend(_cfg(tmp_path, **kw), platform="win32")


# ---------------------------------------------------------------------------
# 1. Platform dispatch / import isolation / honest description
# ---------------------------------------------------------------------------
def test_get_sandbox_backend_dispatches_by_platform():
    assert isinstance(get_sandbox_backend(platform="win32"), WindowsSandboxBackend)
    assert isinstance(get_sandbox_backend(platform="linux"), LinuxSandboxBackend)
    default = get_sandbox_backend()
    if sys.platform.startswith("win"):
        assert isinstance(default, WindowsSandboxBackend)
    else:
        assert isinstance(default, LinuxSandboxBackend)


def test_windows_import_path_never_imports_resource_or_linux_backend():
    """Simulate sys.platform=win32 in a fresh interpreter: ais.sandbox must not pull in resource or ais.sandbox.linux."""
    repo_root = Path(__file__).resolve().parents[2]
    code = r"""
import sys, shutil, subprocess, ctypes, json, tempfile, time, pathlib, ast, dataclasses, abc, os
import ais.engines  # preload engine imports under the real platform
for k in [m for m in sys.modules if m == "ais.sandbox" or m.startswith("ais.sandbox.")]:
    del sys.modules[k]
sys.modules.pop("resource", None)
sys.platform = "win32"
import ais.sandbox as s
assert "ais.sandbox.linux" not in sys.modules, "ais.sandbox.linux imported on win32"
assert "resource" not in sys.modules, "resource imported on win32"
b = s.get_sandbox_backend()
assert type(b).__name__ == "WindowsSandboxBackend", type(b).__name__
assert b.describe()["sandbox_mode"] == "subprocess-jobobject+audit-hook"
# LinuxSandboxBackend is only a fail-closed placeholder on win32, not the POSIX module
try:
    s.LinuxSandboxBackend().run("PARAMS={}\ndef build(p): return None\n", {})
    raise AssertionError("placeholder must refuse to run")
except RuntimeError:
    pass
print("WIN_IMPORT_OK")
"""
    cp = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=str(repo_root))
    assert cp.returncode == 0, cp.stderr
    assert "WIN_IMPORT_OK" in cp.stdout


def test_windows_describe_is_honest():
    b = WindowsSandboxBackend(SandboxConfig())
    d = b.describe()
    assert d["sandbox_mode"] == "subprocess-jobobject+audit-hook"
    assert d["platform"] == "windows"
    assert d["status"].startswith("implemented")
    assert d["S1_isolation"]["mode"] == "subprocess+python-Isolated+JobObject"
    assert d["S2_network"]["mode"] == "deny"
    assert d["S3_fs_write"]["mode"] == "workdir-only"
    assert "TEMP" in d["S3_fs_write"]["detail"] and "workdir" in d["S3_fs_write"]["detail"]
    assert d["S4_limits"]["job_object_class"] == JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS == 9
    assert set(d["S4_limits"]["job_object_flags"]) == {
        "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
        "JOB_OBJECT_LIMIT_PROCESS_MEMORY",
        "JOB_OBJECT_LIMIT_ACTIVE_PROCESS",
        "JOB_OBJECT_LIMIT_JOB_TIME",
    }
    low = d["limitations"].lower()
    assert "defense-in-depth" in low and "not a kernel boundary" in low
    assert "appcontainer" in low  # honestly states the stronger tier is not claimed here


# ---------------------------------------------------------------------------
# 2. Minimal Windows child environment
# ---------------------------------------------------------------------------
def test_windows_child_env_is_minimal_and_redirected(tmp_path, monkeypatch):
    monkeypatch.setenv("AIS_LLM_API_KEY", "sk-leak-test-12345")
    monkeypatch.setenv("MY_SECRET_TOKEN", "supersecret-value")
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    wd = str(tmp_path / "task-workdir")
    cfg = SandboxConfig()
    env = cfg.child_env(wd, platform="win32")

    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMP", "TEMP", "TMPDIR"):
        assert env[key] == wd, key
    assert env["AIS_SANDBOX"] == "1"
    assert env["PYTHONNOUSERSITE"] == "1" and env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["PYTHONUTF8"] == "1"
    assert env["SystemRoot"] == r"C:\Windows"
    assert ";" in env["PATH"] and "System32" in env["PATH"]
    py_dir = os.path.dirname(os.path.abspath(sys.executable))
    assert py_dir in env["PATH"].split(";")
    assert "AIS_LLM_API_KEY" not in env and "MY_SECRET_TOKEN" not in env
    assert not any(tok in k.upper() for k in env for tok in ("API_KEY", "SECRET", "TOKEN", "PASSWORD"))
    assert set(env) == {
        "PATH",
        "SystemRoot",
        "SystemDrive",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "TMPDIR",
        "TMP",
        "TEMP",
        "LANG",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONNOUSERSITE",
        "PYTHONHASHSEED",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "AIS_SANDBOX",
    }
    # POSIX child env is unchanged (asserted on POSIX hosts)
    if not sys.platform.startswith("win"):
        posix = cfg.child_env(wd)
        assert posix["PATH"] == "/usr/local/bin:/usr/bin:/bin"
        assert "SystemRoot" not in posix
        assert posix["HOME"] == wd and posix["TMPDIR"] == wd and posix["TEMP"] == wd


# ---------------------------------------------------------------------------
# 3. Job Object structure + attach / terminate / close logic (fake kernel32)
# ---------------------------------------------------------------------------
class _FakeApi:
    def __init__(self, *, create=0x1234, set_ok=True, assign_ok=True, terminate_ok=True, error=5):
        self.job = create
        self.set_ok = set_ok
        self.assign_ok = assign_ok
        self.terminate_ok = terminate_ok
        self.error = error
        self.calls: list[str] = []
        self.info = None
        self.closed: list[int] = []
        self.assigned: list[tuple[int, int]] = []
        self.terminated: list[tuple[int, int]] = []

    def last_error(self):
        return self.error

    def create_job(self):
        self.calls.append("create")
        return self.job

    def set_information(self, job, info):
        self.calls.append("set")
        self.info = info
        return self.set_ok

    def assign(self, job, handle):
        self.calls.append("assign")
        self.assigned.append((job, handle))
        return self.assign_ok

    def terminate(self, job, code=1):
        self.calls.append("terminate")
        self.terminated.append((job, code))
        return self.terminate_ok

    def close(self, job):
        self.calls.append("close")
        self.closed.append(job)
        return True


class _FakeProc:
    def __init__(self, handle=4242, pid=999):
        self._handle = handle
        self.pid = pid
        self.killed = False

    def kill(self):
        self.killed = True


def test_job_limit_struct_is_class9_with_configured_caps():
    cfg = SandboxConfig(memory_mb=256, cpu_seconds=7)
    info = win.build_job_limit_info(cfg)
    assert win.JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS == 9
    assert win.JOB_OBJECT_LIMIT_FLAGS == (0x2000 | 0x100 | 0x8 | 0x4)
    assert info.BasicLimitInformation.LimitFlags == win.JOB_OBJECT_LIMIT_FLAGS
    assert info.BasicLimitInformation.PerJobUserTimeLimit == 7 * 10_000_000
    assert info.BasicLimitInformation.ActiveProcessLimit == 1
    assert info.ProcessMemoryLimit == 256 * 1024 * 1024
    assert ctypes.sizeof(win.JOBOBJECT_EXTENDED_LIMIT_INFORMATION) > 0
    summary = win.job_limit_summary(cfg)
    assert summary["class"] == 9
    assert summary["process_memory_limit_bytes"] == 256 * 1024 * 1024
    assert summary["job_user_time_limit_100ns"] == 7 * 10_000_000
    assert summary["active_process_limit"] == 1


def test_attach_job_object_success_records_limits_and_assigns_handle():
    cfg = SandboxConfig(memory_mb=512, cpu_seconds=30)
    api = _FakeApi()
    att = win.attach_job_object(_FakeProc(handle=4242), cfg, api=api)
    assert att.attached is True and att.job == 0x1234 and att.error is None
    assert api.calls == ["create", "set", "assign"]
    assert api.info.BasicLimitInformation.ActiveProcessLimit == 1
    assert api.info.BasicLimitInformation.PerJobUserTimeLimit == 30 * 10_000_000
    assert api.info.ProcessMemoryLimit == 512 * 1024 * 1024
    assert api.assigned == [(0x1234, 4242)]
    assert att.limits["active_process_limit"] == 1


def test_attach_job_object_failures_are_reported_not_raised():
    cfg = SandboxConfig()
    # CreateJobObjectW fails -> no handle to close
    api = _FakeApi(create=None, error=5)
    att = win.attach_job_object(_FakeProc(), cfg, api=api)
    assert att.attached is False and "CreateJobObjectW_failed" in att.error and "5" in att.error
    assert "close" not in api.calls
    # SetInformationJobObject fails -> job closed
    api = _FakeApi(set_ok=False, error=87)
    att = win.attach_job_object(_FakeProc(), cfg, api=api)
    assert att.attached is False and "SetInformationJobObject_failed" in att.error and api.closed == [0x1234]
    # AssignProcessToJobObject fails (e.g. permission denied) -> job closed, recorded
    api = _FakeApi(assign_ok=False, error=5)
    att = win.attach_job_object(_FakeProc(), cfg, api=api)
    assert att.attached is False and "AssignProcessToJobObject_failed" in att.error and api.closed == [0x1234]


def test_attach_job_object_non_windows_host_is_honest():
    if os.name == "nt":
        pytest.skip("POSIX-host branch")
    att = win.attach_job_object(_FakeProc(), SandboxConfig())
    assert att.attached is False
    assert att.error == "job_object_unavailable:not-a-windows-host"
    assert att.limits["class"] == 9


def test_terminate_process_tree_uses_job_then_falls_back():
    api = _FakeApi(terminate_ok=True)
    att = win.JobAttachment(job=0x1234, attached=True, api=api)
    proc = _FakeProc()
    assert win.terminate_process_tree(proc, att) == "TerminateJobObject"
    assert api.terminated == [(0x1234, 1)] and proc.killed is False
    # job terminate fails -> falls back to process kill (+ taskkill on Windows)
    api2 = _FakeApi(terminate_ok=False)
    att2 = win.JobAttachment(job=0x1234, attached=True, api=api2)
    proc2 = _FakeProc()
    assert win.terminate_process_tree(proc2, att2) in ("proc.kill", "taskkill/T+proc.kill")
    assert proc2.killed is True
    # no attachment -> process kill
    proc3 = _FakeProc()
    assert win.terminate_process_tree(proc3, None) in ("proc.kill", "taskkill/T+proc.kill")
    assert proc3.killed is True


def test_close_job_closes_handle_and_marks_detached():
    api = _FakeApi()
    att = win.JobAttachment(job=0x1234, attached=True, api=api)
    win.close_job(att)
    assert api.closed == [0x1234]
    assert att.attached is False and att.job is None
    win.close_job(att)  # idempotent
    assert api.closed == [0x1234]


# ---------------------------------------------------------------------------
# 4. Windows backend run() orchestration (real isolated subprocess on any host)
# ---------------------------------------------------------------------------
def test_windows_orchestration_static_check_rejects_before_spawn(tmp_path):
    b = _win_backend(tmp_path)
    r = b.run(_attack("import os\nos.system('id')\n"), {})
    assert not r.ok and r.error_code == IMPORT_BLOCKED
    assert r.duration_s < 0.5  # no child process spawned
    assert r.sandbox_mode == "subprocess-jobobject+audit-hook"


def test_windows_orchestration_network_blocked_by_audit_hook(tmp_path):
    b = _win_backend(tmp_path)
    r = b.run(_attack('import socket\nsocket.getaddrinfo("example.com", 80)\n'), {})
    assert not r.ok and r.error_code == EXEC_NETWORK_BLOCKED, r.message
    assert any("socket" in e for e in r.blocked_events)


def test_windows_orchestration_timeout_kills_and_reports(tmp_path):
    b = _win_backend(tmp_path, wall_seconds=1.5, cpu_seconds=20)
    t0 = time.time()
    r = b.run(_attack("import time\ntime.sleep(999)\n"), {})
    elapsed = time.time() - t0
    assert not r.ok and r.error_code == EXEC_TIMEOUT, f"{r.error_code} {r.message}"
    assert elapsed < 8
    assert r.result["job_object"]["attached"] is (os.name == "nt")
    assert r.result["job_object"]["kill_method"] in ("TerminateJobObject", "taskkill/T+proc.kill", "proc.kill")


def test_windows_orchestration_env_no_secret_leak(tmp_path, monkeypatch):
    monkeypatch.setenv("AIS_LLM_API_KEY", "sk-leak-test-12345")
    monkeypatch.setenv("MY_SECRET_TOKEN", "supersecret-value")
    b = _win_backend(tmp_path)
    r = b.run("PARAMS = {}\n\n\ndef build(p):\n    return None\n", {})
    assert r.error_code == GEOMETRY_EMPTY
    assert r.env_keys
    assert "AIS_LLM_API_KEY" not in r.env_keys and "MY_SECRET_TOKEN" not in r.env_keys
    for k in r.env_keys:
        assert not any(tok in k.upper() for tok in ("API_KEY", "SECRET", "TOKEN", "PASSWORD"))
    assert "USERPROFILE" in r.env_keys and "LOCALAPPDATA" in r.env_keys  # Windows allow-list took effect
    if os.name != "nt":
        assert r.result["job_object"]["attached"] is False
        assert r.result["limitations"] and "Job Object not attached" in r.result["limitations"][0]


def test_windows_orchestration_real_build123d_export_and_contract(tmp_path):
    b = _win_backend(tmp_path, wall_seconds=90, cpu_seconds=60, memory_mb=2048)
    script = '''from build123d import Box

PARAMS = {"length": 20.0, "width": 10.0, "height": 6.0}


def build(p):
    return Box(float(p["length"]), float(p["width"]), float(p["height"]))
'''
    art = tmp_path / "artifacts"
    r = b.run(script, {"length": 25.0, "width": 10.0, "height": 6.0}, artifact_dir=str(art))
    assert r.ok, f"{r.error_code} {r.message}\n{r.traceback_excerpt}"
    assert r.error_code is None
    assert r.step_path and os.path.exists(r.step_path)
    assert r.stl_path and os.path.exists(r.stl_path)
    with open(r.step_path, "rb") as fh:
        assert fh.read(13) == b"ISO-10303-21;"
    assert r.model_bbox_size is not None
    assert abs(r.model_bbox_size[0] - 25.0) <= 0.01
    assert abs(r.model_bbox_size[1] - 10.0) <= 0.01
    assert abs(r.model_bbox_size[2] - 6.0) <= 0.01
    assert r.model_volume is not None and abs(r.model_volume - 25.0 * 10.0 * 6.0) <= 1e-3
    assert not os.path.exists(r.workdir)  # artifact_dir given -> workdir cleaned
    assert r.sandbox_mode == "subprocess-jobobject+audit-hook"
    assert "job_object" in r.result and r.result["job_object"]["limits"]["active_process_limit"] == 1
    if os.name != "nt":
        assert r.result["job_object"]["attached"] is False
        assert "limitations" in r.result
    # SandboxResult contract matches the Linux backend field-for-field
    # (on win32, LinuxSandboxBackend is a fail-closed placeholder that refuses to
    # run, so only POSIX hosts can run it; the SandboxResult dataclass fields are
    # still compared on every OS)
    if os.name != "nt":
        linux_res = LinuxSandboxBackend(_cfg(tmp_path)).run(_attack("import os\n"), {})
        assert set(r.to_dict().keys()) == set(linux_res.to_dict().keys())
    assert set(SandboxResult.__dataclass_fields__) == set(r.to_dict().keys())


def test_windows_orchestration_build_failure_is_structured_and_no_fake_artifacts(tmp_path):
    b = _win_backend(tmp_path)
    script = '''PARAMS = {}


def build(p):
    raise ValueError("bracket height must be > 0")
'''
    r = b.run(script, {})
    assert not r.ok
    assert r.error_code == EXEC_CRASH
    assert "bracket height must be > 0" in r.message
    assert r.step_path is None and r.stl_path is None
    assert not os.path.exists(r.workdir)  # failed workdir cleaned (no fake preview artifacts)


def test_windows_orchestration_empty_geometry_is_reported(tmp_path):
    b = _win_backend(tmp_path)
    r = b.run("PARAMS = {}\ndef build(p):\n    return None\n", {})
    assert not r.ok and r.error_code == GEOMETRY_EMPTY
    assert r.step_path is None and r.stl_path is None


def test_windows_orchestration_syntax_error_is_reported(tmp_path):
    b = _win_backend(tmp_path)
    r = b.run("def build(:\n", {})
    assert not r.ok and r.error_code == SYNTAX_ERROR


def test_windows_orchestration_systemexit_is_contained(tmp_path):
    b = _win_backend(tmp_path)
    r = b.run("PARAMS = {}\ndef build(p):\n    raise SystemExit(7)\n", {})
    assert not r.ok and r.error_code == EXEC_CRASH
    assert "SystemExit" in r.message


def test_windows_orchestration_fails_closed_when_child_cannot_start(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.python_executable = str(tmp_path / "no-such-python.exe")
    b = WindowsSandboxBackend(cfg, platform="win32")
    r = b.run("PARAMS = {}\ndef build(p):\n    return None\n", {})
    assert not r.ok
    assert r.error_code == ENGINE_UNAVAILABLE
    assert "failed to start" in r.message
    assert r.step_path is None and r.stl_path is None


def test_windows_backend_refuses_non_windows_platform(tmp_path):
    b = WindowsSandboxBackend(_cfg(tmp_path), platform="linux")
    r = b.run("PARAMS = {}\ndef build(p):\n    return None\n", {})
    assert not r.ok and r.error_code == EXEC_CRASH
    assert "requires win32" in r.message


def test_build123d_adapter_dispatches_through_get_sandbox_backend(monkeypatch, tmp_path):
    import ais.sandbox as sandbox_pkg
    from ais.engines import build123d_adapter as b3

    if not b3.ENGINE_AVAILABLE:
        pytest.skip("build123d not installed in this environment")
    called = {}

    class _FakeBackend:
        def run(self, script, params, artifact_dir=None):
            called["args"] = (script, params, artifact_dir)
            return SandboxResult(ok=True, sandbox_mode="fake", step_path="s", stl_path="t")

    def _fake_get(config=None, platform=None):
        called["config"] = config
        return _FakeBackend()

    monkeypatch.setattr(sandbox_pkg, "get_sandbox_backend", _fake_get)
    adapter = b3.Build123dAdapter(SandboxConfig(workdir_root=str(tmp_path)))
    res = adapter.build("PARAMS={}\ndef build(p): return None\n", {"a": 1}, str(tmp_path / "art"))
    assert res.ok is True
    assert called["config"] is adapter.sandbox_config
    assert called["args"][1] == {"a": 1}
    src = Path(b3.__file__).read_text(encoding="utf-8")
    assert "LinuxSandboxBackend" not in src and "ais.sandbox.linux" not in src


def test_runner_path_helpers_are_separator_aware(tmp_path):
    """Direct unit test of runner helpers (devnull + containment)."""
    import importlib.util

    from ais.sandbox.linux import RUNNER_PATH

    spec = importlib.util.spec_from_file_location("ais_runner_winmod", str(RUNNER_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    assert mod._is_devnull("/dev/null") is True
    assert mod._is_devnull("nul") is True
    assert mod._is_devnull("NUL") is True
    assert mod._is_devnull(r"\\.\nul") is True
    assert mod._is_devnull(r"\\.\NUL") is True
    if sys.platform != "win32":
        wd = str(tmp_path / "wd")
        assert mod._under(os.path.join(wd, "a.txt"), wd) is True
        assert mod._under(wd, wd) is True
        assert mod._under(wd + "-evil/a.txt", wd) is False


# ---------------------------------------------------------------------------
# 5. Native Windows only (real Job Object + real build123d modeling)
# ---------------------------------------------------------------------------
@WIN_ONLY
def test_windows_native_job_object_attached_and_limits(tmp_path):
    cfg = _cfg(tmp_path, wall_seconds=90, cpu_seconds=60, memory_mb=2048)
    b = WindowsSandboxBackend(cfg)  # default platform = win32 on Windows
    script = '''from build123d import Box

PARAMS = {"length": 20.0}


def build(p):
    return Box(float(p["length"]), 10.0, 6.0)
'''
    art = tmp_path / "art"
    r = b.run(script, {"length": 25.0}, artifact_dir=str(art))
    assert r.ok, f"{r.error_code} {r.message}\n{r.traceback_excerpt}"
    assert r.result["job_object"]["attached"] is True, r.result["job_object"]
    assert r.result["job_object"]["limits"]["active_process_limit"] == 1
    assert r.result["job_object"]["limits"]["process_memory_limit_bytes"] == 2048 * 1024 * 1024
    assert r.result["job_object"]["limits"]["job_user_time_limit_100ns"] == 60 * 10_000_000
    assert r.model_bbox_size and abs(r.model_bbox_size[0] - 25.0) <= 0.01
    assert r.step_path and os.path.exists(r.step_path)
    assert r.stl_path and os.path.exists(r.stl_path)


@WIN_ONLY
def test_windows_native_timeout_terminates_whole_job(tmp_path):
    b = WindowsSandboxBackend(_cfg(tmp_path, wall_seconds=2.0, cpu_seconds=20))
    t0 = time.time()
    r = b.run(_attack("import time\ntime.sleep(999)\n"), {})
    assert time.time() - t0 < 10
    assert not r.ok and r.error_code == EXEC_TIMEOUT, f"{r.error_code} {r.message}"
    assert r.result["job_object"]["attached"] is True
    assert r.result["job_object"]["kill_method"] == "TerminateJobObject"


@WIN_ONLY
def test_windows_native_memory_limit_enforced(tmp_path):
    b = WindowsSandboxBackend(_cfg(tmp_path, memory_mb=256, wall_seconds=30, cpu_seconds=20))
    r = b.run(_attack("x = bytearray(2 * 1024 ** 3)\n"), {})
    assert not r.ok
    assert r.error_code == "EXEC_MEMORY_LIMIT", f"{r.error_code} {r.message}"


@WIN_ONLY
def test_windows_native_real_modeling_plate_bracket_and_param_edit(tmp_path):
    """Real Windows runner: P01 (mounting plate), P02 (bracket), P01 hole_d edit via the real Job Object backend."""
    from ais.pipeline.parametric import recompute_with_edits, run_part

    cfg = SandboxConfig(workdir_root=str(tmp_path / "wb"), wall_seconds=120, cpu_seconds=90, memory_mb=2048)
    for pid in ("P01", "P02"):
        spec, script = load_part(pid)
        res = run_part(spec, script, artifact_dir=str(tmp_path / pid), sandbox_config=cfg)
        assert res.build["ok"] is True, res.build
        assert res.passed is True, (pid, res.gate_fail_ids())
        assert os.path.exists(res.build["step_path"]) and os.path.exists(res.build["stl_path"])
    # parameter edit on the mounting plate: hole_d 6 -> 8 mm, gates re-run at 0.01 mm
    spec, script = load_part("P01")
    edited = recompute_with_edits(spec, script, {"hole_d": 8.0}, artifact_dir=str(tmp_path / "P01-edit"), sandbox_config=cfg)
    assert edited.build["ok"] is True, edited.build
    assert edited.passed is True, edited.gate_fail_ids()
    diams = [h["diameter"] for h in edited.measurement["holes"]]
    assert diams and all(abs(d - 8.0) <= 0.01 for d in diams), diams


@WIN_ONLY
def test_runner_under_windows_separators(tmp_path):
    import importlib.util

    from ais.sandbox.linux import RUNNER_PATH

    spec = importlib.util.spec_from_file_location("ais_runner_winpaths", str(RUNNER_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    wd = str(tmp_path / "wd")
    assert mod._under(os.path.join(wd, "a.txt"), wd) is True
    assert mod._under(wd.upper(), wd) is True  # normcase handles drive-letter/Windows case
    assert mod._under(wd + "-evil" + os.sep + "a.txt", wd) is False
