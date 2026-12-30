"""M0: `ais doctor` prints environment, engine, dual brain, sandbox 4 elements, approval red lines."""

from __future__ import annotations

from ais.cli import doctor_report, main


def test_doctor_report_has_required_sections():
    report = doctor_report()
    assert report["engine"]["name"] == "build123d"
    assert report["engine"]["available"] is True
    assert report["engine"]["build123d"] == "0.15.0"
    assert report["llm_dual_brain"]["mode"] in ("cloud", "local")
    assert "api_key" not in report["llm_dual_brain"]
    sb = report["sandbox_4_elements"]
    for key in ("S1_isolation", "S2_network", "S3_fs_write", "S4_limits"):
        assert key in sb
    assert set(report["approval_red_lines"]) == {"publish_github", "install_software", "spend_money", "delete_file"}


def test_doctor_cli_output_and_no_key_leak(capsys, monkeypatch):
    secret = "sk-doctor-secret-abcdef123456"
    monkeypatch.setenv("AIS_LLM_API_KEY", secret)
    monkeypatch.setenv("AIS_LLM_MODE", "cloud")
    monkeypatch.setenv("AIS_LLM_MODEL", "gpt-test")
    rc = main(["doctor"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "LLM dual brain" in out
    assert "key_configured=True" in out
    assert "sandbox mode: subprocess-rlimit+audit-hook" in out
    assert "S1 isolation" in out and "S2 network" in out and "S3 fs write" in out and "S4 limits" in out
    assert "approval red lines" in out
    for action in ("publish_github", "install_software", "spend_money", "delete_file"):
        assert action in out
    assert secret not in out
    assert "sk-doctor" not in out
