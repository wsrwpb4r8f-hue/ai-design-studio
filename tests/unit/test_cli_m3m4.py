"""M4 CLI tests: `ais serve` (loopback default), `ais param` (0-LLM), `ais export` (L5 validated)."""

from __future__ import annotations

import json

import pytest
from conftest import load_part

from ais.cli import build_parser, main
from ais.pipeline import run_part
from ais.storage import ProjectStore


def test_parser_has_serve_param_export_with_loopback_default():
    parser = build_parser()
    a = parser.parse_args(["serve"])
    assert a.command == "serve" and a.host == "127.0.0.1" and a.port == 8000 and a.func.__name__ == "cmd_serve"
    a = parser.parse_args(["param", "prj_x", "hole_d=8", "length=120"])
    assert a.project == "prj_x" and a.assignments == ["hole_d=8", "length=120"]
    a = parser.parse_args(["export", "prj_x", "--format", "step,stl", "--version", "2"])
    assert a.project == "prj_x" and a.format == "step,stl" and a.version == 2


def test_serve_uses_loopback_by_default(monkeypatch, tmp_path):
    import ais.server as server_mod

    called = {}

    def fake_run_server(host="127.0.0.1", port=8000, *, data_dir=None):
        called.update({"host": host, "port": port, "data_dir": data_dir})

    monkeypatch.setattr(server_mod, "run_server", fake_run_server)
    rc = main(["serve", "--port", "8123", "--data-dir", str(tmp_path)])
    assert rc == 0
    assert called == {"host": "127.0.0.1", "port": 8123, "data_dir": str(tmp_path)}


def test_cli_doctor_still_works(capsys):
    rc = main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "LLM dual brain" in out and "sandbox mode:" in out


def _seed_preview_project(data_dir, tmp_path, sandbox_config) -> str:
    """Create a project with a preview_ready v1 (P01 reference script, deterministic)."""
    store = ProjectStore(data_dir)
    pid = store.create_project("CLI 测试项目")["project_id"]
    spec, script = load_part("P01")
    run = run_part(spec, script, artifact_dir=tmp_path / "seed-run", sandbox_config=sandbox_config)
    assert run.passed is True, run.gate_fail_ids()
    store.save_version(
        pid,
        1,
        spec=spec,
        script=script,
        artifacts={"step": run.build["step_path"], "stl": run.build["stl_path"]},
        measure=run.measurement,
        checks=run.checks,
        repair_log={"version": 1, "round": 0, "rounds": [], "passed_after": True},
        version_meta={"version": 1, "status": "preview_ready", "passed": True, "outcome": "first_pass", "repair_round": 0},
        advance_current=True,
    )
    store.update_project(pid, state="PREVIEW_READY", last_good_version=1)
    return pid


def test_cli_param_zero_llm_and_export_l5(tmp_path, sandbox_config, monkeypatch, capsys):
    data = tmp_path / "data"
    monekypatch_root = tmp_path / "sbx"
    monkeypatch.setenv("AIS_TMPDIR", str(monekypatch_root))
    pid = _seed_preview_project(data, tmp_path, sandbox_config)
    store = ProjectStore(data)

    # ---- ais param: 0-LLM recompute (hole_d 6 -> 8) -> new version v2
    rc = main(["param", pid, "hole_d=8", "--data-dir", str(data)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["version"] == 2 and out["passed"] is True and out["llm_calls"] == 0
    assert out["outcome"] == "param_edit" and out["edits_applied"] == {"hole_d": 8}
    assert out["gate_fail_ids"] == []
    assert all(c["status"] in ("pass", "warning", "not_applicable") for c in out["checks"])
    v2 = store.version_view(pid, 2)
    assert all(abs(h["diameter"] - 8.0) <= 0.01 for h in v2["measure"]["holes"])
    assert v2["repair_log"]["source"] == "param_edit" and v2["repair_log"]["edits_applied"] == {"hole_d": 8}
    assert store.load_project(pid)["current_version"] == 2

    # ---- invalid edit is rejected before the sandbox (exit code 2, clear error code)
    rc = main(["param", pid, "hole_d=999", "--data-dir", str(data)])
    err = capsys.readouterr().err
    assert rc == 2 and "VALUE_OUT_OF_RANGE" in err
    rc = main(["param", pid, "hole_inset=30", "--data-dir", str(data)])
    err = capsys.readouterr().err
    assert rc == 2 and "HOLE_OUT_OF_BOUNDS" in err
    rc = main(["param", pid, "nope=1", "--data-dir", str(data)])
    assert rc == 2 and "unknown parameter" in capsys.readouterr().err
    rc = main(["param", pid, "hole_d=abc", "--data-dir", str(data)])
    assert rc == 2 and "numeric" in capsys.readouterr().err
    rc = main(["param", "prj_missing", "hole_d=8", "--data-dir", str(data)])
    assert rc == 2
    assert store.list_versions(pid) == [1, 2]  # no version created by rejected edits

    # ---- ais export (current version v2): STEP + STL copied and L5-validated
    out_dir = tmp_path / "export-v2"
    rc = main(["export", pid, "--format", "step,stl", "--out", str(out_dir), "--data-dir", str(data)])
    exp = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert exp["version"] == 2
    assert exp["exported"]["step"]["valid"] is True and exp["exported"]["stl"]["valid"] is True
    step_file = out_dir / f"{pid}_v2_part.step"
    stl_file = out_dir / f"{pid}_v2_part.stl"
    assert step_file.exists() and stl_file.exists()
    assert step_file.read_text(encoding="utf-8", errors="ignore").startswith("ISO-10303-21;")
    assert stl_file.stat().st_size > 100
    assert exp["exported"]["step"]["details"]["header_ok"] is True
    assert exp["exported"]["step"]["details"]["solids"] == 1
    assert exp["exported"]["stl"]["details"]["watertight"] is True

    # ---- export an older version explicitly (回退查看 + 导出)
    out_v1 = tmp_path / "export-v1"
    rc = main(["export", pid, "--version", "1", "--format", "step", "--out", str(out_v1), "--data-dir", str(data)])
    exp1 = json.loads(capsys.readouterr().out)
    assert rc == 0 and exp1["version"] == 1 and exp1["exported"]["step"]["valid"] is True
    assert (out_v1 / f"{pid}_v1_part.step").exists()

    # ---- export error cases
    assert main(["export", pid, "--version", "99", "--data-dir", str(data)]) == 2
    capsys.readouterr()
    assert main(["export", pid, "--format", "dxf", "--data-dir", str(data)]) == 2
    capsys.readouterr()
    assert main(["export", "prj_missing", "--data-dir", str(data)]) == 2
    capsys.readouterr()
