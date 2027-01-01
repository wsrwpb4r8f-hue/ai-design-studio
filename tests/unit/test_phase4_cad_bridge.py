"""Phase 4 第一棒：SolidWorks / AutoCAD Local Agent 桥接框架单元测试。

覆盖：
  * 协议：BridgeCapability / BridgeJobRequest / BridgeJobResult 序列化往返与 JSON 校验、
    统一错误码、路径穿越/注入参数拒绝、结果不变量（executed=False / unavailable 必须有 reasons）；
  * 探测：Linux 诚实 ``unavailable``（platform_not_windows / pywin32_missing，零崩溃）；
    模拟 Windows 无 pywin32；模拟 Windows 有 mock COM 对象两条路径；
  * SolidWorks / AutoCAD 适配器：dry-run 脚本/操作清单生成（含「需本机真机验证」标注）、
    非 Windows fail-closed、mock COM 真执行路径（含 COM 异常诚实失败）、batch_script 禁用；
  * Local Bridge Agent：只允许 127.0.0.1 绑定、缺/错 token 拒绝、路径白名单/穿越/符号链接逃逸拒绝、
    命令参数白名单/注入拒绝、默认关闭不自动启动；
  * HTTP API 全契约：``GET /api/v2/bridge/status``、``POST /api/v2/bridge/plan``（含下载）、
    ``POST /api/v2/bridge/execute`` 默认 403 BRIDGE_DISABLED / 打开开关后 503 BRIDGE_UNAVAILABLE，
    全响应零假成功（executed 永远为 false）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ais.bridge import (
    AGENT_ROUTES,
    AgentConfig,
    AutoCADBridge,
    BRIDGE_ACTIONS,
    BridgeCapability,
    BridgeJobRequest,
    BridgeJobResult,
    BridgeProtocolError,
    CAD_TARGETS,
    ERROR_CODES,
    LOOPBACK_HOST,
    LocalBridgeAgent,
    PROG_IDS,
    PROTOCOL_VERSION,
    SolidWorksBridge,
    generate_autocad_script,
    generate_pairing_token,
    generate_solidworks_macro,
    probe_all,
    probe_capability,
    validate_allowed_path,
    validate_bind_host,
    verify_token,
)
from ais.bridge.agent_server import extract_bearer_token
from ais.bridge.probe import module_available, registry_has_progid, windows_process_running
from ais.bridge.protocol import (
    error_http_status,
    planned_result,
    reason_to_error_code,
    unavailable_result,
    validate_parameters,
    validate_path_text,
)
from ais.config import load_settings
from ais.server import create_app


# --------------------------------------------------------------------------- #
# Fixtures: real STEP + minimal DXF/DWG/DWG-like files (module-scoped, fast)
# --------------------------------------------------------------------------- #
MINIMAL_DXF = "0\nSECTION\n2\nHEADER\n0\nENDSEC\n0\nEOF\n"


@pytest.fixture(scope="module")
def cad_files(tmp_path_factory):
    d = tmp_path_factory.mktemp("phase4-bridge-files")
    step = d / "part.step"
    import build123d as bd

    assert bd.export_step(bd.Box(20, 10, 5), str(step))
    dxf = d / "drawing.dxf"
    dxf.write_text(MINIMAL_DXF, encoding="utf-8")
    dwg = d / "drawing.dwg"
    dwg.write_bytes(b"AC1027" + b"\x00" * 16)
    bad_step = d / "bad.step"
    bad_step.write_text("this is not a step file\n", encoding="utf-8")
    txt = d / "notes.txt"
    txt.write_text("hello\n", encoding="utf-8")
    return {"dir": d, "step": step, "dxf": dxf, "dwg": dwg, "bad_step": bad_step, "txt": txt}


def _make_app(tmp_path):
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    app = create_app(settings=settings)
    return app, TestClient(app)


@pytest.fixture()
def bridge_env(tmp_path, cad_files):
    app, tc = _make_app(tmp_path)
    store = app.state.store
    store.create_project("Phase4 桥接测试", project_id="p4-demo")
    store.save_version(
        "p4-demo",
        1,
        spec={"title": "bridge demo"},
        script="# placeholder\n",
        artifacts={"step": str(cad_files["step"])},
    )
    store.save_version("p4-demo", 2, spec={"title": "no step"}, script="# placeholder\n", artifacts={})
    return app, tc, store


# --------------------------------------------------------------------------- #
# 1) Protocol: constants, JSON validation, invariants
# --------------------------------------------------------------------------- #
def test_protocol_constants_and_error_code_table():
    assert CAD_TARGETS == ("solidworks", "autocad")
    assert BRIDGE_ACTIONS == ("probe", "import_step", "open_drawing", "export_pdf", "batch_script")
    assert PROG_IDS == {"solidworks": "SldWorks.Application", "autocad": "AutoCAD.Application"}
    for code in (
        "BRIDGE_DISABLED",
        "BRIDGE_UNAVAILABLE",
        "PLATFORM_NOT_WINDOWS",
        "PYWIN32_MISSING",
        "SOLIDWORKS_NOT_INSTALLED",
        "AUTOCAD_NOT_INSTALLED",
        "SCRIPT_EXECUTION_DISABLED",
        "PATH_TRAVERSAL_DETECTED",
        "PATH_NOT_ALLOWED",
        "COMMAND_REJECTED",
        "INVALID_TOKEN",
        "TOKEN_REQUIRED",
        "BIND_ADDRESS_NOT_ALLOWED",
    ):
        assert code in ERROR_CODES, code
        assert isinstance(ERROR_CODES[code]["http_status"], int)
        assert ERROR_CODES[code]["description"]
    assert error_http_status("BRIDGE_DISABLED") == 403
    assert error_http_status("BRIDGE_UNAVAILABLE") == 503
    assert error_http_status("NO_SUCH_CODE") == 500
    assert reason_to_error_code("platform_not_windows") == "PLATFORM_NOT_WINDOWS"
    assert reason_to_error_code("batch_script_disabled") == "SCRIPT_EXECUTION_DISABLED"
    assert reason_to_error_code("something_else") == "BRIDGE_UNAVAILABLE"


def test_protocol_request_roundtrip_and_json_validation():
    req = BridgeJobRequest(
        target="solidworks",
        action="import_step",
        source_path="/work/part.step",
        output_path="/work/out.sldprt",
        parameters={"configuration": "Default", "quality": 1},
    )
    assert req.dry_run is True
    rt = BridgeJobRequest.from_json(req.to_json())
    assert rt.to_dict() == req.to_dict()
    assert BridgeJobRequest.from_dict(req.to_dict()).to_dict() == req.to_dict()

    with pytest.raises(BridgeProtocolError) as ei:
        BridgeJobRequest(target="freecad", action="probe")
    assert ei.value.code == "INVALID_TARGET"

    with pytest.raises(BridgeProtocolError) as ei:
        BridgeJobRequest(target="solidworks", action="run_script")
    assert ei.value.code == "INVALID_ACTION"

    with pytest.raises(BridgeProtocolError) as ei:
        BridgeJobRequest.from_dict({"target": "solidworks", "action": "import_step"})
    assert ei.value.code == "INVALID_REQUEST"  # import_step requires source_path

    with pytest.raises(BridgeProtocolError) as ei:
        BridgeJobRequest.from_dict({"target": "solidworks", "action": "export_pdf", "source_path": "/work/a.step"})
    assert ei.value.code == "INVALID_REQUEST"  # export_pdf requires output_path

    with pytest.raises(BridgeProtocolError) as ei:
        BridgeJobRequest.from_dict({"target": "solidworks", "action": "probe", "unexpected": 1})
    assert ei.value.code == "INVALID_REQUEST"

    with pytest.raises(BridgeProtocolError) as ei:
        BridgeJobRequest.from_json("{not json")
    assert ei.value.code == "INVALID_REQUEST"

    # path traversal / control chars / relative path
    for bad in ("/work/../etc/passwd", "C:\\work\\..\\secret.step", "/work/a\x00.step"):
        with pytest.raises(BridgeProtocolError) as ei:
            validate_path_text(bad)
        assert ei.value.code == "PATH_TRAVERSAL_DETECTED"
    for bad in ("relative/part.step", "", "   ", "/work/" + "a" * 1100):
        with pytest.raises(BridgeProtocolError) as ei:
            validate_path_text(bad)
        assert ei.value.code == "INVALID_PATH"

    # parameters: flat scalars only, no injection chars, key regex
    assert validate_parameters({"configuration": "Default", "quality": 1, "fast": True}) == {
        "configuration": "Default",
        "quality": 1,
        "fast": True,
    }
    with pytest.raises(BridgeProtocolError) as ei:
        validate_parameters({"nested": {"a": 1}})
    assert ei.value.code == "INVALID_PARAMETER"
    with pytest.raises(BridgeProtocolError) as ei:
        validate_parameters({"configuration": "Default; rm -rf /"})
    assert ei.value.code == "COMMAND_REJECTED"
    with pytest.raises(BridgeProtocolError) as ei:
        validate_parameters({"Bad-Key": "x"})
    assert ei.value.code == "COMMAND_REJECTED"
    with pytest.raises(BridgeProtocolError) as ei:
        validate_parameters({"configuration": "x"}, allowed_keys={"other"})
    assert ei.value.code == "COMMAND_REJECTED"


def test_protocol_result_invariants_and_serialization():
    req = BridgeJobRequest(target="solidworks", action="import_step", source_path="/work/part.step")

    planned = planned_result(req, script_plan={"steps": ["a"], "scripts": {}})
    assert planned.status == "planned" and planned.executed is False and planned.dry_run is True
    assert planned.validate() == []
    rt = BridgeJobResult.from_json(planned.to_json())
    assert rt.to_dict() == planned.to_dict()
    assert rt.to_dict()["schema_version"] == PROTOCOL_VERSION

    unavail = unavailable_result(req, reasons=["platform_not_windows", "pywin32_missing"])
    assert unavail.status == "unavailable" and unavail.executed is False
    assert unavail.error_code == "PLATFORM_NOT_WINDOWS"
    assert unavail.validate() == []

    # dry_run + executed=True is forbidden
    bad = BridgeJobResult(job_id=req.job_id, target="solidworks", action="import_step", status="ok", executed=True, dry_run=True)
    assert any("dry_run results must never claim executed=True" in e for e in bad.validate())
    # unavailable without reasons / error_code is forbidden
    bad2 = BridgeJobResult(job_id=req.job_id, target="solidworks", action="import_step", status="unavailable")
    errs2 = bad2.validate()
    assert any("requires an error_code" in e for e in errs2)
    assert any("requires non-empty reasons" in e for e in errs2)
    # ok with error_code forbidden
    bad3 = BridgeJobResult(
        job_id=req.job_id, target="solidworks", action="import_step", status="ok", error_code="COM_ERROR", reasons=["x"]
    )
    assert any("status='ok' must not carry an error_code" in e for e in bad3.validate())
    # tampered schema_version rejected on from_dict
    tampered = planned.to_dict()
    tampered["schema_version"] = "bridge.v0"
    with pytest.raises(BridgeProtocolError):
        BridgeJobResult.from_dict(tampered)


def test_capability_roundtrip_and_invariants():
    cap = probe_capability("solidworks", platform_name="linux", module_probe=lambda n: False,
                          registry_probe=lambda p: None, process_probe=lambda e: None)
    assert cap.validate() == []
    assert BridgeCapability.from_dict(cap.to_dict()).to_dict() == cap.to_dict()
    assert cap.available is False and cap.reasons

    bad_avail = BridgeCapability(target="solidworks", available=True, platform="linux", is_windows=False, reasons=[], installed=True)
    assert any("non-Windows machine cannot be available" in e for e in bad_avail.validate())

    bad_no_reason = BridgeCapability(target="solidworks", available=False, platform="linux", is_windows=False, reasons=[])
    assert any("must explain why" in e for e in bad_no_reason.validate())

    bad_avail_reason = BridgeCapability(
        target="solidworks", available=True, platform="win32", is_windows=True, pywin32_available=True,
        installed=True, reasons=["pywin32_missing"],
    )
    assert any("must not carry blocking reasons" in e for e in bad_avail_reason.validate())


# --------------------------------------------------------------------------- #
# 2) Probe: Linux honest unavailable + simulated Windows paths
# --------------------------------------------------------------------------- #
def test_probe_linux_honest_unavailable_and_zero_crash():
    report = probe_all()
    assert report["probe_mode"] == "read_only_no_cad_launch"
    assert report["requires_real_machine_verification"] is True
    assert report["any_target_available"] is False
    assert report["platform"]["is_windows"] is (sys.platform.startswith("win"))
    for target in CAD_TARGETS:
        cap = report["targets"][target]
        assert cap["available"] is False
        assert cap["requires_real_machine_verification"] is True
        assert cap["reasons"], f"{target} unavailable must carry reasons"
        assert cap["prog_id"] == PROG_IDS[target]
        assert cap["honesty_note"]
    if not sys.platform.startswith("win"):
        assert report["platform"]["is_windows"] is False
        for target in CAD_TARGETS:
            cap = report["targets"][target]
            assert "platform_not_windows" in cap["reasons"]
            assert "pywin32_missing" in cap["reasons"]
            assert cap["registry_progid_found"] is None
            assert cap["process_running"] is None
            assert cap["installed"] is False
        assert registry_has_progid("SldWorks.Application") is None
        assert windows_process_running(("SLDWORKS.exe",)) is None

    assert module_available("definitely_not_a_real_module_xyz") is False
    # module probe that raises must be swallowed → False (zero crash)
    def boom(_name):
        raise RuntimeError("boom")

    cap = probe_capability("solidworks", platform_name="linux", module_probe=boom)
    assert cap.pywin32_available is False and cap.available is False

    with pytest.raises(ValueError):
        probe_capability("freecad")


def test_probe_simulated_windows_without_pywin32():
    # Windows + SolidWorks installed (registry says yes) but pywin32 missing
    cap = probe_capability(
        "solidworks",
        platform_name="win32",
        module_probe=lambda n: False,
        registry_probe=lambda prog: prog == "SldWorks.Application",
        process_probe=lambda exes: False,
    )
    assert cap.is_windows is True
    assert cap.available is False
    assert "pywin32_missing" in cap.reasons
    assert "platform_not_windows" not in cap.reasons
    assert "solidworks_not_installed" not in cap.reasons
    assert cap.registry_progid_found is True and cap.installed is True
    assert cap.honesty_note

    # Windows + pywin32 missing + not installed → both reasons
    cap2 = probe_capability(
        "solidworks",
        platform_name="win32",
        module_probe=lambda n: False,
        registry_probe=lambda prog: False,
        process_probe=lambda exes: False,
    )
    assert cap2.available is False
    assert "pywin32_missing" in cap2.reasons and "solidworks_not_installed" in cap2.reasons
    assert cap2.installed is False

    # AutoCAD not installed reason
    cap3 = probe_capability(
        "autocad",
        platform_name="win32",
        module_probe=lambda n: n in ("win32com.client", "comtypes"),
        registry_probe=lambda prog: False,
        process_probe=lambda exes: False,
    )
    assert "autocad_not_installed" in cap3.reasons
    assert cap3.available is False and cap3.pywin32_available is True and cap3.comtypes_available is True

    # probes that raise must not crash
    def boom_probe(_x):
        raise OSError("probe failed")

    cap4 = probe_capability(
        "autocad",
        platform_name="win32",
        module_probe=lambda n: n == "win32com.client",
        registry_probe=boom_probe,
        process_probe=boom_probe,
    )
    assert cap4.available is False and cap4.registry_progid_found is False and cap4.process_running is None
    assert "autocad_not_installed" in cap4.reasons


def test_probe_simulated_windows_available_when_pywin32_and_cad_confirmed():
    cap = probe_capability(
        "solidworks",
        platform_name="win32",
        module_probe=lambda n: n == "win32com.client",
        registry_probe=lambda prog: prog == "SldWorks.Application",
        process_probe=lambda exes: False,
    )
    assert cap.available is True
    assert cap.reasons == []
    assert cap.installed is True
    assert cap.requires_real_machine_verification is True
    assert cap.validate() == []

    # Installed confirmed by running process only (registry miss)
    cap2 = probe_capability(
        "autocad",
        platform_name="win32",
        module_probe=lambda n: n == "win32com.client",
        registry_probe=lambda prog: False,
        process_probe=lambda exes: "acad.exe" in exes,
    )
    assert cap2.available is True and cap2.installed is True
    assert cap2.process_running is True and cap2.registry_progid_found is False
    assert cap2.validate() == []


# --------------------------------------------------------------------------- #
# 3) SolidWorks adapter
# --------------------------------------------------------------------------- #
def test_solidworks_dry_run_macro_generation_and_honesty():
    plan = generate_solidworks_macro(
        "import_step",
        source_path="/work/part.step",
        output_path="/work/out.sldprt",
        parameters={"configuration": "Default"},
    )
    assert plan["target"] == "solidworks" and plan["action"] == "import_step"
    assert plan["language"] == "vba"
    assert plan["executed"] is False and plan["dry_run"] is True
    assert plan["requires_real_machine_verification"] is True
    assert "需本机 SolidWorks 真机验证" in plan["verification_note"]
    vba = plan["scripts"]["vba"]
    py = plan["scripts"]["python"]
    assert "REQUIRES REAL SOLIDWORKS MACHINE VERIFICATION" in vba
    assert 'CreateObject("SldWorks.Application")' in vba
    assert 'LoadFile4("/work/part.step"' in vba
    assert "SaveAs3" in vba and "/work/out.sldprt" in vba
    assert "win32com.client.Dispatch('SldWorks.Application')" in py
    assert "LoadFile4('/work/part.step'" in py
    assert plan["api_calls"] == ["Dispatch('SldWorks.Application')", "LoadFile4", "SaveAs3"]
    assert len(plan["steps"]) >= 3
    assert any("真机核对" in s for s in plan["steps"])

    pdf_plan = generate_solidworks_macro("export_pdf", source_path="/work/part.slddrw", output_path="/work/out.pdf")
    assert "OpenDoc6" in pdf_plan["scripts"]["vba"] and "SaveAs3" in pdf_plan["scripts"]["vba"]
    assert "/work/out.pdf" in pdf_plan["scripts"]["vba"]
    draw_plan = generate_solidworks_macro("open_drawing", source_path="/work/part.slddrw")
    assert "OpenDoc6" in draw_plan["scripts"]["vba"] and "SaveAs3" not in draw_plan["scripts"]["vba"]

    with pytest.raises(BridgeProtocolError) as ei:
        generate_solidworks_macro("batch_script", source_path="/work/part.step")
    assert ei.value.code == "UNSUPPORTED_ACTION_FOR_TARGET"
    with pytest.raises(BridgeProtocolError) as ei:
        generate_solidworks_macro("export_pdf", source_path="/work/part.slddrw")
    assert ei.value.code == "INVALID_REQUEST"
    with pytest.raises(BridgeProtocolError) as ei:
        generate_solidworks_macro("import_step", source_path='/work/a";evil.step')
    assert ei.value.code == "COMMAND_REJECTED"
    with pytest.raises(BridgeProtocolError) as ei:
        generate_solidworks_macro("import_step", source_path="/work/a\nb.step")
    assert ei.value.code == "PATH_TRAVERSAL_DETECTED"


def test_solidworks_execute_linux_fail_closed():
    bridge = SolidWorksBridge(platform_name="linux", module_probe=lambda n: False)
    cap = bridge.capability()
    assert cap.available is False and "platform_not_windows" in cap.reasons

    # probe: always honest read-only
    probe_req = BridgeJobRequest(target="solidworks", action="probe")
    r_probe = bridge.execute(probe_req)
    assert r_probe.status == "ok" and r_probe.executed is False
    assert r_probe.details["capability"]["available"] is False
    assert r_probe.validate() == []

    # dry-run on Linux still yields a reviewable draft (never executed)
    req = BridgeJobRequest(target="solidworks", action="import_step", source_path="/work/part.step")
    r_plan = bridge.execute(req)
    assert r_plan.status == "planned" and r_plan.executed is False and r_plan.dry_run is True
    assert "需本机 SolidWorks 真机验证" in r_plan.details["script_plan"]["verification_note"]
    assert r_plan.validate() == []

    # not authorized (dry_run=False, allow_execute default False) → BRIDGE_DISABLED
    req_exec = BridgeJobRequest(
        target="solidworks", action="import_step", source_path="/work/part.step", dry_run=False
    )
    r_noauth = bridge.execute(req_exec)
    assert r_noauth.status == "unavailable" and r_noauth.executed is False
    assert r_noauth.error_code == "BRIDGE_DISABLED"
    assert r_noauth.reasons == ["execution_not_authorized"]
    assert r_noauth.validate() == []

    # authorized but Linux → unavailable with real reasons
    r_linux = bridge.execute(req_exec, allow_execute=True)
    assert r_linux.status == "unavailable" and r_linux.executed is False
    assert r_linux.error_code == "PLATFORM_NOT_WINDOWS"
    assert "platform_not_windows" in r_linux.reasons
    assert r_linux.details["capability"]["available"] is False
    assert r_linux.validate() == []

    # batch_script is never supported by the SolidWorks adapter
    r_batch = bridge.execute(BridgeJobRequest(target="solidworks", action="batch_script", dry_run=False), allow_execute=True)
    assert r_batch.status == "unavailable" and r_batch.error_code == "UNSUPPORTED_ACTION_FOR_TARGET"
    assert r_batch.executed is False


class _FakeSolidWorksDoc:
    def __init__(self, app):
        self.app = app

    def SaveAs3(self, out, ver, opts):
        self.app.calls.append(("SaveAs3", (out, ver, opts)))
        return 0


class _FakeSolidWorksApp:
    def __init__(self):
        self.calls = []
        self.fail_load = False

    def LoadFile4(self, src, arg, data, errors):
        self.calls.append(("LoadFile4", (src, arg, data, errors)))
        if self.fail_load:
            return None
        return _FakeSolidWorksDoc(self)

    def OpenDoc6(self, src, typ, opts, cfg, errors, warnings):
        self.calls.append(("OpenDoc6", (src, typ, opts, cfg, errors, warnings)))
        return _FakeSolidWorksDoc(self)


def _install_fake_win32com(monkeypatch, app):
    dispatched: list[str] = []

    def Dispatch(prog_id):
        dispatched.append(prog_id)
        return app

    pkg = types.ModuleType("win32com")
    client = types.ModuleType("win32com.client")
    client.Dispatch = Dispatch
    pkg.client = client
    monkeypatch.setitem(sys.modules, "win32com", pkg)
    monkeypatch.setitem(sys.modules, "win32com.client", client)
    return dispatched


def test_solidworks_execute_simulated_windows_with_mock_com(monkeypatch):
    fake_app = _FakeSolidWorksApp()
    dispatched = _install_fake_win32com(monkeypatch, fake_app)

    bridge = SolidWorksBridge(
        platform_name="win32",
        registry_probe=lambda prog: prog == "SldWorks.Application",
        process_probe=lambda exes: False,
    )
    cap = bridge.capability()
    assert cap.available is True and cap.pywin32_available is True

    # import_step → LoadFile4 + SaveAs3
    req = BridgeJobRequest(
        target="solidworks",
        action="import_step",
        source_path="/work/part.step",
        output_path="/work/out.sldprt",
        dry_run=False,
    )
    res = bridge.execute(req, allow_execute=True)
    assert res.status == "ok" and res.executed is True and res.dry_run is False
    assert res.validate() == []
    assert dispatched == ["SldWorks.Application"]
    assert fake_app.calls[0][0] == "LoadFile4" and fake_app.calls[0][1][0] == "/work/part.step"
    assert fake_app.calls[1] == ("SaveAs3", ("/work/out.sldprt", 0, 2))
    assert res.details["api_calls"] == ["Dispatch:SldWorks.Application", "LoadFile4", "SaveAs3"]
    assert res.requires_real_machine_verification is True

    # export_pdf → OpenDoc6(docType=3) + SaveAs3 pdf
    fake_app.calls.clear()
    req_pdf = BridgeJobRequest(
        target="solidworks",
        action="export_pdf",
        source_path="/work/part.slddrw",
        output_path="/work/out.pdf",
        dry_run=False,
    )
    res_pdf = bridge.execute(req_pdf, allow_execute=True)
    assert res_pdf.status == "ok" and res_pdf.executed is True
    assert fake_app.calls[0][0] == "OpenDoc6" and fake_app.calls[0][1][1] == 3
    assert fake_app.calls[1] == ("SaveAs3", ("/work/out.pdf", 0, 2))

    # open_drawing → OpenDoc6 only
    fake_app.calls.clear()
    req_open = BridgeJobRequest(
        target="solidworks", action="open_drawing", source_path="/work/part.slddrw", dry_run=False
    )
    res_open = bridge.execute(req_open, allow_execute=True)
    assert res_open.status == "ok" and res_open.executed is True
    assert [c[0] for c in fake_app.calls] == ["OpenDoc6"]

    # COM returning None → honest error, never fake success
    fake_app.fail_load = True
    res_fail = bridge.execute(req, allow_execute=True)
    assert res_fail.status == "error" and res_fail.executed is False
    assert res_fail.error_code == "COM_ERROR" and res_fail.reasons == ["com_error"]
    assert res_fail.details["side_effects_uncertain"] is True
    assert res_fail.validate() == []


def test_solidworks_execute_com_import_error_is_honest(monkeypatch):
    # Make sure no real/fake win32com is importable for this path
    monkeypatch.delitem(sys.modules, "win32com", raising=False)
    monkeypatch.delitem(sys.modules, "win32com.client", raising=False)

    bridge = SolidWorksBridge(
        platform_name="win32",
        module_probe=lambda n: n == "win32com.client",  # claims available...
        registry_probe=lambda prog: True,
        process_probe=lambda exes: False,
    )
    assert bridge.capability().available is True
    req = BridgeJobRequest(target="solidworks", action="import_step", source_path="/work/part.step", dry_run=False)
    res = bridge.execute(req, allow_execute=True)
    # ...but the real import fails → COM_ERROR, executed=False (zero fake success)
    assert res.status == "error" and res.executed is False
    assert res.error_code == "COM_ERROR"
    assert "ModuleNotFoundError" in (res.error_message or "") or "win32com" in (res.error_message or "")


# --------------------------------------------------------------------------- #
# 4) AutoCAD adapter
# --------------------------------------------------------------------------- #
def test_autocad_script_generation_and_injection_rejection():
    plan = generate_autocad_script("open_drawing", source_path="/work/drawing.dxf")
    assert plan["target"] == "autocad" and plan["extension"] == ".scr"
    assert plan["language"] == "autocad-scr"
    assert plan["executed"] is False and plan["dry_run"] is True
    assert plan["requires_real_machine_verification"] is True
    assert "需本机 AutoCAD 真机验证" in plan["verification_note"]
    scr = plan["scripts"]["scr"]
    assert "REQUIRES REAL AUTOCAD MACHINE VERIFICATION" in scr
    assert "FILEDIA 0" in scr and '_.OPEN "/work/drawing.dxf"' in scr
    assert "_.ZOOM _E" in scr
    assert scr.rstrip().endswith("FILEDIA 1")
    assert "_.-PLOT" not in scr
    assert plan["commands"] == ["FILEDIA", "_.OPEN", "_.ZOOM", "FILEDIA"]

    pdf = generate_autocad_script(
        "export_pdf", source_path="/work/drawing.dxf", output_path="/work/drawing.pdf"
    )
    scr_pdf = pdf["scripts"]["scr"]
    assert "_.-PLOT" in scr_pdf and "DWG To PDF.pc3" in scr_pdf
    assert '"/work/drawing.pdf"' in scr_pdf
    assert "_.-PLOT" in pdf["commands"]

    batch = generate_autocad_script("batch_script", source_path="/work/drawing.dwg")
    assert "_.-PLOT" not in batch["scripts"]["scr"]

    with pytest.raises(BridgeProtocolError) as ei:
        generate_autocad_script("import_step", source_path="/work/part.step")
    assert ei.value.code == "UNSUPPORTED_ACTION_FOR_TARGET"
    with pytest.raises(BridgeProtocolError) as ei:
        generate_autocad_script("export_pdf", source_path="/work/drawing.dxf")
    assert ei.value.code == "INVALID_REQUEST"
    # script injection via quote / semicolon / newline
    for bad in ('/work/a.dxf"; _ERASE ALL', "/work/a.dxf; _ERASE ALL"):
        with pytest.raises(BridgeProtocolError) as ei:
            generate_autocad_script("open_drawing", source_path=bad)
        assert ei.value.code == "COMMAND_REJECTED"
    with pytest.raises(BridgeProtocolError) as ei:
        generate_autocad_script("open_drawing", source_path="/work/a.dxf\n_ERASE")
    assert ei.value.code == "PATH_TRAVERSAL_DETECTED"
    with pytest.raises(BridgeProtocolError) as ei:
        generate_autocad_script("open_drawing", source_path="/work/../secret.dxf")
    assert ei.value.code == "PATH_TRAVERSAL_DETECTED"


class _FakePlot:
    def __init__(self, app):
        self.app = app

    def PlotToFile(self, out):
        self.app.calls.append(("Plot.PlotToFile", (out,)))
        return self.app.plot_result


class _FakeAutoCADDoc:
    def __init__(self, app):
        self.app = app
        self.Plot = _FakePlot(app)


class _FakeDocuments:
    def __init__(self, app):
        self.app = app

    def Open(self, src):
        self.app.calls.append(("Documents.Open", (src,)))
        return _FakeAutoCADDoc(self.app)


class _FakeAutoCADApp:
    def __init__(self):
        self.calls = []
        self.plot_result = True
        self.Documents = _FakeDocuments(self)

    def ZoomExtents(self):
        self.calls.append(("ZoomExtents", ()))


def test_autocad_execute_linux_and_simulated_windows_com(monkeypatch):
    # --- Linux fail-closed ---
    linux_bridge = AutoCADBridge(platform_name="linux", module_probe=lambda n: False)
    r_plan = linux_bridge.execute(BridgeJobRequest(target="autocad", action="open_drawing", source_path="/work/d.dxf"))
    assert r_plan.status == "planned" and r_plan.executed is False
    assert "需本机 AutoCAD 真机验证" in r_plan.details["script_plan"]["verification_note"]

    r_step = linux_bridge.execute(
        BridgeJobRequest(target="autocad", action="import_step", source_path="/work/part.step"), allow_execute=True
    )
    assert r_step.status == "unavailable" and r_step.error_code == "UNSUPPORTED_ACTION_FOR_TARGET"
    assert r_step.executed is False

    req_exec = BridgeJobRequest(target="autocad", action="open_drawing", source_path="/work/d.dxf", dry_run=False)
    r_noauth = linux_bridge.execute(req_exec)
    assert r_noauth.status == "unavailable" and r_noauth.error_code == "BRIDGE_DISABLED"
    assert r_noauth.reasons == ["execution_not_authorized"]

    r_linux = linux_bridge.execute(req_exec, allow_execute=True)
    assert r_linux.status == "unavailable" and r_linux.executed is False
    assert r_linux.error_code == "PLATFORM_NOT_WINDOWS"
    assert "platform_not_windows" in r_linux.reasons

    # batch_script real execution is always disabled (even if allow_execute=True)
    r_batch = linux_bridge.execute(
        BridgeJobRequest(target="autocad", action="batch_script", source_path="/work/d.dxf", dry_run=False),
        allow_execute=True,
    )
    assert r_batch.status == "unavailable" and r_batch.executed is False
    assert r_batch.error_code == "SCRIPT_EXECUTION_DISABLED"
    assert r_batch.reasons == ["batch_script_disabled"]

    # --- Simulated Windows + mock COM ---
    fake_app = _FakeAutoCADApp()
    dispatched = _install_fake_win32com(monkeypatch, fake_app)
    win_bridge = AutoCADBridge(
        platform_name="win32",
        registry_probe=lambda prog: prog == "AutoCAD.Application",
        process_probe=lambda exes: False,
    )
    assert win_bridge.capability().available is True

    res_open = win_bridge.execute(req_exec, allow_execute=True)
    assert res_open.status == "ok" and res_open.executed is True and res_open.dry_run is False
    assert res_open.validate() == []
    assert dispatched == ["AutoCAD.Application"]
    assert ("Documents.Open", ("/work/d.dxf",)) in fake_app.calls
    assert ("ZoomExtents", ()) in fake_app.calls
    assert res_open.details["api_calls"] == ["Dispatch:AutoCAD.Application", "Documents.Open", "ZoomExtents"]

    fake_app.calls.clear()
    req_pdf = BridgeJobRequest(
        target="autocad", action="export_pdf", source_path="/work/d.dxf", output_path="/work/d.pdf", dry_run=False
    )
    res_pdf = win_bridge.execute(req_pdf, allow_execute=True)
    assert res_pdf.status == "ok" and res_pdf.executed is True
    assert ("Plot.PlotToFile", ("/work/d.pdf",)) in fake_app.calls
    assert res_pdf.details["api_calls"] == ["Dispatch:AutoCAD.Application", "Documents.Open", "Plot.PlotToFile"]

    # PlotToFile False → honest COM_ERROR
    fake_app.plot_result = False
    res_plot_fail = win_bridge.execute(req_pdf, allow_execute=True)
    assert res_plot_fail.status == "error" and res_plot_fail.executed is False
    assert res_plot_fail.error_code == "COM_ERROR"


# --------------------------------------------------------------------------- #
# 5) Local Bridge Agent security contract
# --------------------------------------------------------------------------- #
def test_agent_default_disabled_bind_loopback_only_and_tokens():
    cfg = AgentConfig()
    assert cfg.host == LOOPBACK_HOST == "127.0.0.1"
    assert cfg.enabled is False and cfg.execution_enabled is False
    agent = LocalBridgeAgent(cfg)
    assert agent.enabled is False
    desc = agent.describe()
    assert desc["enabled"] is False and desc["auto_start"] is False and desc["listens_on_network"] is False
    assert desc["bind_host"] == "127.0.0.1" and desc["token_required"] is True
    assert desc["script_execution_default"] == "disabled"
    assert desc["routes"] == AGENT_ROUTES
    assert cfg.token not in json.dumps(desc, ensure_ascii=False)  # never echo the token
    assert AGENT_ROUTES["status"]["path"] == "/agent/v1/status"
    assert AGENT_ROUTES["plan"]["path"] == "/agent/v1/plan"
    assert AGENT_ROUTES["jobs"]["path"] == "/agent/v1/jobs"

    # disabled agent rejects even with a valid token; start() never listens
    with pytest.raises(BridgeProtocolError) as ei:
        agent.handle("status", {}, token=cfg.token)
    assert ei.value.code == "BRIDGE_DISABLED"
    with pytest.raises(BridgeProtocolError) as ei:
        agent.start()
    assert ei.value.code == "BRIDGE_DISABLED"

    # bind host: 127.0.0.1 only
    assert validate_bind_host("127.0.0.1") == "127.0.0.1"
    for bad_host in ("0.0.0.0", "::", "::1", "localhost", "192.168.1.10", "", None):
        with pytest.raises(BridgeProtocolError) as ei:
            validate_bind_host(bad_host)
        assert ei.value.code == "BIND_ADDRESS_NOT_ALLOWED"
        with pytest.raises(BridgeProtocolError):
            AgentConfig(host=bad_host)

    # token strength + constant-time verification semantics
    t1, t2 = generate_pairing_token(), generate_pairing_token()
    assert t1 != t2 and len(t1) >= 40 and len(t2) >= 40
    assert verify_token(t1, t1) is True
    for missing in (None, "", "   "):
        with pytest.raises(BridgeProtocolError) as ei:
            verify_token(missing, t1)
        assert ei.value.code == "TOKEN_REQUIRED"
    with pytest.raises(BridgeProtocolError) as ei:
        verify_token(t2, t1)
    assert ei.value.code == "INVALID_TOKEN"
    assert extract_bearer_token(f"Bearer {t1}") == t1
    assert extract_bearer_token("Basic abc") is None
    assert extract_bearer_token(None) is None


def test_agent_path_whitelist_traversal_and_symlink_escape(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    inside = root / "part.step"
    inside.write_text("ISO-10303-21;\n", encoding="utf-8")
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    outside = secret_dir / "secret.step"
    outside.write_text("ISO-10303-21;\n", encoding="utf-8")
    link = root / "link.step"
    os.symlink(outside, link)

    resolved = validate_allowed_path(str(inside), (str(root),))
    assert resolved == inside.resolve()

    with pytest.raises(BridgeProtocolError) as ei:
        validate_allowed_path(str(root / ".." / "secret" / "secret.step"), (str(root),))
    assert ei.value.code == "PATH_TRAVERSAL_DETECTED"

    with pytest.raises(BridgeProtocolError) as ei:
        validate_allowed_path(str(outside), (str(root),))
    assert ei.value.code == "PATH_NOT_ALLOWED"

    # symlink inside root pointing outside → resolve() catches escape
    with pytest.raises(BridgeProtocolError) as ei:
        validate_allowed_path(str(link), (str(root),))
    assert ei.value.code == "PATH_NOT_ALLOWED"

    # relative path + no roots + filesystem root as root
    with pytest.raises(BridgeProtocolError) as ei:
        validate_allowed_path("part.step", (str(root),))
    assert ei.value.code == "INVALID_PATH"
    with pytest.raises(BridgeProtocolError) as ei:
        validate_allowed_path(str(inside), ())
    assert ei.value.code == "PATH_NOT_ALLOWED"
    with pytest.raises(BridgeProtocolError) as ei:
        validate_allowed_path(str(inside), ("/",))
    assert ei.value.code == "PATH_NOT_ALLOWED"


def test_agent_plan_dry_run_token_and_command_parameter_whitelist(tmp_path, cad_files):
    root = tmp_path / "work"
    root.mkdir()
    step = root / "part.step"
    step.write_bytes(cad_files["step"].read_bytes())
    outside = tmp_path / "outside.step"
    outside.write_bytes(cad_files["step"].read_bytes())

    cfg = AgentConfig(
        enabled=True,
        execution_enabled=False,
        allowed_roots=(str(root),),
        token="T" * 48,
    )
    agent = LocalBridgeAgent(cfg, bridges={
        "solidworks": SolidWorksBridge(platform_name="linux", module_probe=lambda n: False),
        "autocad": AutoCADBridge(platform_name="linux", module_probe=lambda n: False),
    })

    # missing / wrong token
    with pytest.raises(BridgeProtocolError) as ei:
        agent.handle("status", None)
    assert ei.value.code == "TOKEN_REQUIRED"
    with pytest.raises(BridgeProtocolError) as ei:
        agent.handle("status", None, token="wrong-token")
    assert ei.value.code == "INVALID_TOKEN"

    status_resp = agent.handle("status", None, token=extract_bearer_token(f"Bearer {cfg.token}"))
    assert status_resp["ok"] is True and status_resp["executed"] is False
    assert status_resp["agent"]["enabled"] is True
    assert status_resp["probe"]["any_target_available"] is False

    # dry-run plan inside allowed root → planned, never executed
    plan_resp = agent.handle(
        "plan",
        {"target": "solidworks", "action": "import_step", "source_path": str(step)},
        token=cfg.token,
    )
    assert plan_resp["ok"] is True and plan_resp["executed"] is False and plan_resp["dry_run"] is True
    assert plan_resp["result"]["status"] == "planned"
    assert plan_resp["result"]["executed"] is False

    # path outside whitelist / traversal / symlink
    with pytest.raises(BridgeProtocolError) as ei:
        agent.handle("plan", {"target": "solidworks", "action": "import_step", "source_path": str(outside)}, token=cfg.token)
    assert ei.value.code == "PATH_NOT_ALLOWED"
    with pytest.raises(BridgeProtocolError) as ei:
        agent.handle(
            "plan",
            {"target": "solidworks", "action": "import_step", "source_path": str(root / ".." / "outside.step")},
            token=cfg.token,
        )
    assert ei.value.code == "PATH_TRAVERSAL_DETECTED"

    # command parameter whitelist + injection rejection
    with pytest.raises(BridgeProtocolError) as ei:
        agent.handle(
            "plan",
            {"target": "solidworks", "action": "import_step", "source_path": str(step), "parameters": {"evil_cmd": "x"}},
            token=cfg.token,
        )
    assert ei.value.code == "COMMAND_REJECTED"
    with pytest.raises(BridgeProtocolError) as ei:
        agent.handle(
            "plan",
            {"target": "solidworks", "action": "import_step", "source_path": str(step), "parameters": {"configuration": "a;calc"}},
            token=cfg.token,
        )
    assert ei.value.code == "COMMAND_REJECTED"

    # plan route refuses dry_run=false; unknown fields/route rejected
    with pytest.raises(BridgeProtocolError) as ei:
        agent.handle(
            "plan",
            {"target": "solidworks", "action": "import_step", "source_path": str(step), "dry_run": False},
            token=cfg.token,
        )
    assert ei.value.code == "INVALID_REQUEST"
    with pytest.raises(BridgeProtocolError) as ei:
        agent.handle("plan", {"target": "solidworks", "action": "import_step", "source_path": str(step), "x": 1}, token=cfg.token)
    assert ei.value.code == "INVALID_REQUEST"
    with pytest.raises(BridgeProtocolError) as ei:
        agent.handle("nope", {}, token=cfg.token)
    assert ei.value.code == "INVALID_REQUEST"
    with pytest.raises(BridgeProtocolError) as ei:
        agent.handle("plan", {"target": "solidworks", "action": "import_step"}, token=cfg.token)
    assert ei.value.code == "INVALID_REQUEST"

    # jobs route: execution disabled by default → BRIDGE_DISABLED
    with pytest.raises(BridgeProtocolError) as ei:
        agent.handle(
            "jobs",
            {"target": "solidworks", "action": "import_step", "source_path": str(step)},
            token=cfg.token,
        )
    assert ei.value.code == "BRIDGE_DISABLED"

    # even with execution_enabled=True on Linux → adapter returns unavailable (never ok)
    cfg2 = AgentConfig(
        enabled=True,
        execution_enabled=True,
        allowed_roots=(str(root),),
        token="U" * 48,
    )
    agent2 = LocalBridgeAgent(cfg2, bridges={
        "solidworks": SolidWorksBridge(platform_name="linux", module_probe=lambda n: False),
        "autocad": AutoCADBridge(platform_name="linux", module_probe=lambda n: False),
    })
    job_resp = agent2.handle(
        "jobs",
        {"target": "solidworks", "action": "import_step", "source_path": str(step)},
        token=cfg2.token,
    )
    assert job_resp["ok"] is False and job_resp["executed"] is False
    assert job_resp["result"]["status"] == "unavailable"
    assert "platform_not_windows" in job_resp["result"]["reasons"]


# --------------------------------------------------------------------------- #
# 6) HTTP API contracts
# --------------------------------------------------------------------------- #
def _walk_executed_true(node) -> bool:
    if isinstance(node, dict):
        if node.get("executed") is True:
            return True
        return any(_walk_executed_true(v) for v in node.values())
    if isinstance(node, list):
        return any(_walk_executed_true(v) for v in node)
    return False


def test_api_status_contract_linux_honest(bridge_env):
    _app, tc, _store = bridge_env
    r = tc.get("/api/v2/bridge/status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["module"] == "cad_bridge"
    assert body["executed"] is False and body["dry_run"] is True
    assert body["agent_enabled"] is False
    assert body["agent"]["enabled"] is False and body["agent"]["auto_start"] is False
    assert body["agent"]["bind_host"] == "127.0.0.1"
    assert body["execution_enabled"] is False
    assert body["probe_mode"] == "read_only_no_cad_launch"
    assert body["requires_real_machine_verification"] is True
    assert "SolidWorks" in body["honesty_note"] and "AutoCAD" in body["honesty_note"]
    assert set(body["targets"]) == {"solidworks", "autocad"}
    for target in ("solidworks", "autocad"):
        cap = body["targets"][target]
        assert cap["available"] is False
        assert cap["reasons"], f"{target} must carry honest reasons"
        assert cap["prog_id"] == PROG_IDS[target]
        assert cap["honesty_note"]
        assert cap["requires_real_machine_verification"] is True
    if not sys.platform.startswith("win"):
        assert body["platform"]["is_windows"] is False
        assert body["any_target_available"] is False
        assert "platform_not_windows" in body["targets"]["solidworks"]["reasons"]

    # existing routes still work
    assert tc.get("/api/health").status_code == 200
    paths = _app.openapi().get("paths", {})
    for p in ("/api/v2/bridge/status", "/api/v2/bridge/plan", "/api/v2/bridge/execute"):
        assert p in paths, f"missing route {p}"
    assert not _walk_executed_true(body)


def test_api_plan_solidworks_project_version_and_download(bridge_env, tmp_path):
    _app, tc, store = bridge_env
    v1_step = store.artifact_path("p4-demo", 1, "step")
    assert v1_step.is_file()
    expected_sha = hashlib.sha256(v1_step.read_bytes()).hexdigest()

    r = tc.post("/api/v2/bridge/plan", json={"target": "solidworks", "project_id": "p4-demo", "version": 1})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["module"] == "cad_bridge"
    assert body["executed"] is False and body["dry_run"] is True
    assert body["target"] == "solidworks"
    assert body["requires_real_machine_verification"] is True
    src = body["source"]
    assert src["kind"] == "project_version"
    assert src["project_id"] == "p4-demo" and src["version"] == 1
    assert src["filename"] == "part.step"
    assert src["sha256"] == expected_sha and src["size_bytes"] > 0
    assert src["signature_checked"] == "step_header_iso_10303_21"
    assert src["geometry_verified"] is False
    assert body["capability"]["available"] is False
    assert body["machine_can_execute"] is False
    assert body["blocked_reasons"] == body["capability"]["reasons"] and body["blocked_reasons"]
    ops = body["operations"]
    assert [op["action"] for op in ops] == ["import_step", "export_pdf"]
    for op in ops:
        assert op["executed"] is False and op["dry_run"] is True
        assert op["requires_real_machine_verification"] is True
        assert "需本机 SolidWorks 真机验证" in op["verification_note"]
        assert "REQUIRES REAL SOLIDWORKS MACHINE VERIFICATION" in op["primary_script"]
        assert op["steps"]
    imp = ops[0]
    assert str(v1_step) in imp["primary_script"]
    assert "LoadFile4" in imp["primary_script"]
    assert imp["output_path"].endswith("part.sldprt")
    pdf = ops[1]
    assert "SaveAs3" in pdf["primary_script"] and pdf["output_path"].endswith("part.pdf")
    assert "executed: false" in body["plan_text"]
    assert "blocked_reasons:" in body["plan_text"]
    assert "需本机 SolidWorks 真机验证" in body["plan_text"]
    assert body["download"]["filename"].startswith("bridge_plan_solidworks_")
    assert body["download"]["filename"].endswith(".txt")
    assert not _walk_executed_true(body)

    # explicit single action + output path
    r2 = tc.post(
        "/api/v2/bridge/plan",
        json={
            "target": "solidworks",
            "action": "export_pdf",
            "project_id": "p4-demo",
            "version": 1,
            "output_path": str(tmp_path / "out.pdf"),
            "parameters": {"quality": 1},
        },
    )
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert [op["action"] for op in b2["operations"]] == ["export_pdf"]
    assert str(tmp_path / "out.pdf") in b2["operations"][0]["primary_script"]

    # downloadable text plan (?download=1)
    rdl = tc.post("/api/v2/bridge/plan?download=1", json={"target": "solidworks", "project_id": "p4-demo", "version": 1})
    assert rdl.status_code == 200
    assert rdl.headers["content-type"].startswith("text/plain")
    assert "attachment" in rdl.headers["content-disposition"]
    assert "bridge_plan_solidworks_" in rdl.headers["content-disposition"]
    assert rdl.text == body["plan_text"]
    assert "executed: false" in rdl.text


def test_api_plan_autocad_scr_preview_and_error_codes(bridge_env, cad_files, tmp_path):
    _app, tc, _store = bridge_env

    # AutoCAD .scr preview for a DXF drawing
    out_pdf = tmp_path / "drawing.pdf"
    r = tc.post(
        "/api/v2/bridge/plan",
        json={
            "target": "autocad",
            "source_path": str(cad_files["dxf"]),
            "action": "export_pdf",
            "output_path": str(out_pdf),
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["executed"] is False and body["dry_run"] is True
    op = body["operations"][0]
    assert op["action"] == "export_pdf" and op["language"] == "autocad-scr"
    assert "需本机 AutoCAD 真机验证" in op["verification_note"]
    scr = op["primary_script"]
    assert "REQUIRES REAL AUTOCAD MACHINE VERIFICATION" in scr
    assert '_.OPEN "' in scr and str(cad_files["dxf"]) in scr
    assert "_.-PLOT" in scr and "DWG To PDF.pc3" in scr
    assert str(out_pdf) in scr
    assert "executed: false" in body["plan_text"]
    assert not _walk_executed_true(body)

    # default autocad actions for DXF → open_drawing + export_pdf
    r_def = tc.post("/api/v2/bridge/plan", json={"target": "autocad", "source_path": str(cad_files["dxf"])})
    assert r_def.status_code == 200, r_def.text
    assert [o["action"] for o in r_def.json()["operations"]] == ["open_drawing", "export_pdf"]
    # DWG source accepted
    r_dwg = tc.post(
        "/api/v2/bridge/plan",
        json={"target": "autocad", "source_path": str(cad_files["dwg"]), "action": "open_drawing"},
    )
    assert r_dwg.status_code == 200, r_dwg.text

    # AutoCAD cannot natively open STEP (direct file or project version)
    r_step = tc.post("/api/v2/bridge/plan", json={"target": "autocad", "source_path": str(cad_files["step"])})
    assert r_step.status_code == 422 and r_step.json()["error"]["code"] == "UNSUPPORTED_SOURCE_FOR_TARGET"
    r_proj = tc.post("/api/v2/bridge/plan", json={"target": "autocad", "project_id": "p4-demo", "version": 1})
    assert r_proj.status_code == 422 and r_proj.json()["error"]["code"] == "UNSUPPORTED_SOURCE_FOR_TARGET"

    # unsupported action for target
    r_imp = tc.post(
        "/api/v2/bridge/plan",
        json={"target": "autocad", "source_path": str(cad_files["dxf"]), "action": "import_step"},
    )
    assert r_imp.status_code == 422 and r_imp.json()["error"]["code"] == "UNSUPPORTED_ACTION_FOR_TARGET"
    r_batch_sw = tc.post(
        "/api/v2/bridge/plan",
        json={"target": "solidworks", "source_path": str(cad_files["step"]), "action": "batch_script"},
    )
    assert r_batch_sw.status_code == 422 and r_batch_sw.json()["error"]["code"] == "UNSUPPORTED_ACTION_FOR_TARGET"
    r_probe_plan = tc.post(
        "/api/v2/bridge/plan",
        json={"target": "solidworks", "source_path": str(cad_files["step"]), "action": "probe"},
    )
    assert r_probe_plan.status_code == 422 and r_probe_plan.json()["error"]["code"] == "INVALID_ACTION"

    # invalid target / action
    r_t = tc.post("/api/v2/bridge/plan", json={"target": "freecad", "source_path": str(cad_files["step"])})
    assert r_t.status_code == 422 and r_t.json()["error"]["code"] == "INVALID_TARGET"
    r_a = tc.post(
        "/api/v2/bridge/plan",
        json={"target": "solidworks", "source_path": str(cad_files["step"]), "action": "run_script"},
    )
    assert r_a.status_code == 422 and r_a.json()["error"]["code"] == "INVALID_ACTION"

    # path traversal rejected
    r_trav = tc.post("/api/v2/bridge/plan", json={"target": "solidworks", "step_path": "../../etc/passwd"})
    assert r_trav.status_code == 422 and r_trav.json()["error"]["code"] == "PATH_TRAVERSAL_DETECTED"
    r_trav2 = tc.post("/api/v2/bridge/plan", json={"target": "solidworks", "step_path": "/tmp/../etc/passwd"})
    assert r_trav2.status_code == 422 and r_trav2.json()["error"]["code"] == "PATH_TRAVERSAL_DETECTED"

    # missing / bad inputs
    r_miss = tc.post("/api/v2/bridge/plan", json={"target": "solidworks"})
    assert r_miss.status_code == 422 and r_miss.json()["error"]["code"] == "MISSING_GEOMETRY_INPUT"
    r_both = tc.post(
        "/api/v2/bridge/plan",
        json={"target": "solidworks", "step_path": str(cad_files["step"]), "project_id": "p4-demo", "version": 1},
    )
    assert r_both.status_code == 422 and r_both.json()["error"]["code"] == "INVALID_REQUEST"
    r_ref = tc.post("/api/v2/bridge/plan", json={"target": "solidworks", "project_id": "p4-demo"})
    assert r_ref.status_code == 422 and r_ref.json()["error"]["code"] == "INVALID_PROJECT_REFERENCE"
    r_pid = tc.post("/api/v2/bridge/plan", json={"target": "solidworks", "project_id": "nope", "version": 1})
    assert r_pid.status_code == 404 and r_pid.json()["error"]["code"] == "PROJECT_NOT_FOUND"
    r_ver = tc.post("/api/v2/bridge/plan", json={"target": "solidworks", "project_id": "p4-demo", "version": 99})
    assert r_ver.status_code == 404 and r_ver.json()["error"]["code"] == "VERSION_NOT_FOUND"
    r_nostep = tc.post("/api/v2/bridge/plan", json={"target": "solidworks", "project_id": "p4-demo", "version": 2})
    assert r_nostep.status_code == 404 and r_nostep.json()["error"]["code"] == "GEOMETRY_NOT_FOUND"

    # file errors
    r_nf = tc.post("/api/v2/bridge/plan", json={"target": "solidworks", "step_path": str(tmp_path / "missing.step")})
    assert r_nf.status_code == 404 and r_nf.json()["error"]["code"] == "FILE_NOT_FOUND"
    r_bad = tc.post("/api/v2/bridge/plan", json={"target": "solidworks", "step_path": str(cad_files["bad_step"])})
    assert r_bad.status_code == 422 and r_bad.json()["error"]["code"] == "INVALID_SOURCE_FILE"
    r_type = tc.post("/api/v2/bridge/plan", json={"target": "solidworks", "step_path": str(cad_files["txt"])})
    assert r_type.status_code == 422 and r_type.json()["error"]["code"] == "INVALID_FILE_TYPE"
    r_out = tc.post(
        "/api/v2/bridge/plan",
        json={
            "target": "solidworks",
            "source_path": str(cad_files["step"]),
            "action": "export_pdf",
            "output_path": str(tmp_path / "out.txt"),
        },
    )
    assert r_out.status_code == 422 and r_out.json()["error"]["code"] == "INVALID_FILE_TYPE"

    # parameter injection rejected
    r_inj = tc.post(
        "/api/v2/bridge/plan",
        json={
            "target": "solidworks",
            "source_path": str(cad_files["step"]),
            "action": "import_step",
            "parameters": {"configuration": "Default; calc.exe"},
        },
    )
    assert r_inj.status_code == 422 and r_inj.json()["error"]["code"] == "COMMAND_REJECTED"


def test_api_execute_fail_closed_403_and_503(bridge_env, cad_files):
    app, tc, _store = bridge_env
    step = str(cad_files["step"])

    # default: execution disabled → 403 BRIDGE_DISABLED, zero fake success
    r = tc.post("/api/v2/bridge/execute", json={"target": "solidworks", "action": "import_step", "source_path": step})
    assert r.status_code == 403, r.text
    body = r.json()
    assert body["ok"] is False and body["executed"] is False
    err = body["error"]
    assert err["code"] == "BRIDGE_DISABLED"
    assert err["reasons"] == ["bridge_execution_disabled"]
    assert err["requested"] == {"target": "solidworks", "action": "import_step"}
    assert err["capability_available"] is False
    assert "platform_not_windows" in err["capability_reasons"]
    assert "零假成功" in err["honesty_note"]
    assert not _walk_executed_true(body)

    # invalid target / action are 422 before the disabled gate
    r_t = tc.post("/api/v2/bridge/execute", json={"target": "freecad", "action": "probe"})
    assert r_t.status_code == 422 and r_t.json()["error"]["code"] == "INVALID_TARGET"
    r_a = tc.post("/api/v2/bridge/execute", json={"target": "solidworks", "action": "run_script"})
    assert r_a.status_code == 422 and r_a.json()["error"]["code"] == "INVALID_ACTION"

    # explicitly flip execution flag → real capability check → 503 BRIDGE_UNAVAILABLE with real reasons
    app.state.bridge_execution_enabled = True
    try:
        r503 = tc.post("/api/v2/bridge/execute", json={"target": "solidworks", "action": "import_step", "source_path": step})
        assert r503.status_code == 503, r503.text
        b503 = r503.json()
        assert b503["ok"] is False and b503["executed"] is False
        e503 = b503["error"]
        assert e503["code"] == "BRIDGE_UNAVAILABLE"
        assert e503["reasons"], "503 must carry real reasons"
        if not sys.platform.startswith("win"):
            assert "platform_not_windows" in e503["reasons"]
        assert e503["capability"]["available"] is False
        assert "fail-closed" in e503["honesty_note"]
        assert not _walk_executed_true(b503)

        # batch_script real execution fixed disabled
        r_batch = tc.post(
            "/api/v2/bridge/execute",
            json={"target": "autocad", "action": "batch_script", "source_path": str(cad_files["dxf"])},
        )
        assert r_batch.status_code == 403, r_batch.text
        assert r_batch.json()["error"]["code"] == "SCRIPT_EXECUTION_DISABLED"
        assert r_batch.json()["error"]["reasons"] == ["batch_script_disabled"]
        assert not _walk_executed_true(r_batch.json())

        # status reflects the flag truthfully
        st = tc.get("/api/v2/bridge/status").json()
        assert st["execution_enabled"] is True and st["agent_enabled"] is False
    finally:
        app.state.bridge_execution_enabled = False
