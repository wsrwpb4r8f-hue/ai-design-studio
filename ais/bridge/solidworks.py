"""SolidWorks COM 桥接适配器（Phase 4 第一棒）。

* **dry-run 优先**：``generate_solidworks_macro()`` 输出可直接核对的 VBA + Python
  操作清单/脚本草案，明确标注「需本机 SolidWorks 真机验证」，永远
  ``executed=False, dry_run=True``；
* **真实 COM 路径**：仅在 Windows + ``pywin32`` + 已确认安装 SolidWorks 且调用方
  显式 ``allow_execute=True, dry_run=False`` 时，才延迟
  ``importlib.import_module("win32com.client")`` 并 ``Dispatch("SldWorks.Application")``；
* **fail-closed**：非 Windows / 缺 pywin32 / 未安装 / 未授权 / 任意 COM 异常，一律
  返回 ``status="unavailable"`` 或 ``status="error"``，绝不假装成功；
* **默认禁用任意脚本**：``batch_script`` 不在支持动作内，直接拒绝。

注意：真实 COM 调用序列（``LoadFile4`` / ``OpenDoc6`` / ``SaveAs3``）按 SolidWorks
API 的常见用法写成清晰接口封装，**尚未在装有 SolidWorks 的 Windows 真机上验证**
（本沙盒是 Linux 无桌面 CAD）；真实机器上需逐项核对返回值与许可。
"""

from __future__ import annotations

import importlib
from typing import Any, Callable

from ais.bridge.probe import ModuleProbe, ProcessProbe, RegistryProbe, probe_capability
from ais.bridge.protocol import (
    BridgeCapability,
    BridgeJobRequest,
    BridgeJobResult,
    BridgeProtocolError,
    PROG_IDS,
    REASON_ACTION_NOT_SUPPORTED,
    REASON_COM_ERROR,
    REASON_EXECUTION_NOT_AUTHORIZED,
    planned_result,
    reason_to_error_code,
    unavailable_result,
    validate_parameters,
    validate_script_safe_path,
)

TARGET = "solidworks"
PROG_ID = PROG_IDS[TARGET]
SUPPORTED_ACTIONS: tuple[str, ...] = ("probe", "import_step", "export_pdf", "open_drawing")
SCRIPT_ACTIONS: tuple[str, ...] = ("import_step", "export_pdf", "open_drawing")
VERIFICATION_NOTE = "需本机 SolidWorks 真机验证"

ConnectFn = Callable[[str], Any]


def _vba_str(value: str) -> str:
    """VBA 字符串字面量（双引号翻倍）。调用方已拒绝不安全字符。"""
    return '"' + value.replace('"', '""') + '"'


def generate_solidworks_macro(
    action: str,
    *,
    source_path: str,
    output_path: str | None = None,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成 SolidWorks dry-run 操作清单 + VBA / Python COM 脚本草案（不执行）。"""
    if action not in SCRIPT_ACTIONS:
        raise BridgeProtocolError(
            "UNSUPPORTED_ACTION_FOR_TARGET",
            f"SolidWorks dry-run 脚本只支持 {list(SCRIPT_ACTIONS)}，收到 {action!r}",
            field="action",
            supported_actions=list(SCRIPT_ACTIONS),
        )
    src = validate_script_safe_path(source_path, field_name="source_path")
    out = validate_script_safe_path(output_path, field_name="output_path") if output_path else None
    params = validate_parameters(parameters)
    if action == "export_pdf" and not out:
        raise BridgeProtocolError("INVALID_REQUEST", "export_pdf requires output_path", field="output_path")
    if params:
        # SOLIDWORKS 宏草案参数仅作审阅标注；不拼进可执行脚本（避免注入）。
        params_note = ", ".join(f"{k}={params[k]!r}" for k in sorted(params))
    else:
        params_note = "(none)"

    steps: list[str] = []
    api_calls: list[str] = [f"Dispatch({PROG_ID!r})"]
    if action == "import_step":
        steps = [
            f"连接本机 SolidWorks COM（ProgID {PROG_ID}；需 Windows + pywin32 + 本机 SolidWorks 授权）",
            f"调用 LoadFile4 导入 STEP：{src}",
            (f"调用 SaveAs3 另存为：{out}" if out else "未指定 output_path：仅导入核对，不保存"),
            "真机核对：导入后的模型树/单位(mm)/实体是否完整（本草案未验证）",
        ]
        api_calls.append("LoadFile4")
        if out:
            api_calls.append("SaveAs3")
    elif action == "open_drawing":
        steps = [
            f"连接本机 SolidWorks COM（ProgID {PROG_ID}）",
            f"调用 OpenDoc6 打开文件（docType=3 swDocDRAWING，静默模式）：{src}",
            "真机核对：工程图视图/图纸格式/字体是否正常显示（本草案未验证）",
        ]
        api_calls.append("OpenDoc6")
    else:  # export_pdf
        steps = [
            f"连接本机 SolidWorks COM（ProgID {PROG_ID}）",
            f"调用 OpenDoc6 打开源文件（docType=3 swDocDRAWING）：{src}",
            f"调用 SaveAs3 导出 PDF：{out}",
            "真机核对：PDF 页数/图纸比例/字体（本草案未验证）",
        ]
        api_calls.extend(["OpenDoc6", "SaveAs3"])

    src_vba = _vba_str(src)
    out_vba = _vba_str(out or "")
    src_py = repr(src)
    out_py = repr(out or "")

    if action == "import_step":
        vba_body = f"""    ' Step 2: import STEP via LoadFile4
    Set swDoc = swApp.LoadFile4({src_vba}, "", Nothing, errors)
    If swDoc Is Nothing Then
        MsgBox "LoadFile4 failed, errors=" & errors
        Exit Sub
    End If
"""
        if out:
            vba_body += f"""    ' Step 3: save (0 = success return code to be checked on real machine)
    Dim saveRes As Long
    saveRes = swDoc.SaveAs3({out_vba}, 0, 2)
    MsgBox "SaveAs3 returned " & saveRes
"""
        py_body = f"""app = win32com.client.Dispatch({PROG_ID!r})
doc = app.LoadFile4({src_py}, "", None, 0)
if doc is None:
    raise RuntimeError("LoadFile4 returned None")
"""
        if out:
            py_body += f"save_res = doc.SaveAs3({out_py}, 0, 2)\nprint('SaveAs3 ->', save_res)\n"
    elif action == "open_drawing":
        vba_body = f"""    ' Step 2: open drawing (docType 3 = swDocDRAWING, options 1 = silent)
    Set swDoc = swApp.OpenDoc6({src_vba}, 3, 1, "", errors, warnings)
    If swDoc Is Nothing Then
        MsgBox "OpenDoc6 failed, errors=" & errors & " warnings=" & warnings
        Exit Sub
    End If
"""
        py_body = f"""app = win32com.client.Dispatch({PROG_ID!r})
doc = app.OpenDoc6({src_py}, 3, 1, "", 0, 0)
if doc is None:
    raise RuntimeError("OpenDoc6 returned None")
"""
    else:  # export_pdf
        vba_body = f"""    ' Step 2: open drawing (docType 3 = swDocDRAWING, options 1 = silent)
    Set swDoc = swApp.OpenDoc6({src_vba}, 3, 1, "", errors, warnings)
    If swDoc Is Nothing Then
        MsgBox "OpenDoc6 failed, errors=" & errors & " warnings=" & warnings
        Exit Sub
    End If
    ' Step 3: export PDF via SaveAs3
    Dim saveRes As Long
    saveRes = swDoc.SaveAs3({out_vba}, 0, 2)
    MsgBox "SaveAs3 returned " & saveRes
"""
        py_body = f"""app = win32com.client.Dispatch({PROG_ID!r})
doc = app.OpenDoc6({src_py}, 3, 1, "", 0, 0)
if doc is None:
    raise RuntimeError("OpenDoc6 returned None")
save_res = doc.SaveAs3({out_py}, 0, 2)
print('SaveAs3 ->', save_res)
"""

    vba_script = f"""' AI Design Studio - SolidWorks bridge DRY-RUN VBA draft
' REQUIRES REAL SOLIDWORKS MACHINE VERIFICATION - NOT EXECUTED IN SANDBOX/CI
' action: {action}
' parameters (review only, not embedded): {params_note}
Option Explicit

Sub Main()
    Dim swApp As Object
    Dim swDoc As Object
    Dim errors As Long
    Dim warnings As Long

    ' Step 1: connect to a locally installed SolidWorks (never auto-launched here)
    Set swApp = CreateObject("{PROG_ID}")
{vba_body}End Sub
"""
    python_script = f"""# AI Design Studio - SolidWorks bridge DRY-RUN Python COM draft
# REQUIRES REAL SOLIDWORKS MACHINE VERIFICATION - NOT EXECUTED IN SANDBOX/CI
# action: {action}
import win32com.client  # pywin32, Windows only

{py_body}"""

    return {
        "target": TARGET,
        "action": action,
        "language": "vba",
        "scripts": {"vba": vba_script, "python": python_script},
        "steps": steps,
        "api_calls": api_calls,
        "source_path": src,
        "output_path": out,
        "parameters_review": params,
        "dry_run": True,
        "executed": False,
        "requires_real_machine_verification": True,
        "verification_note": VERIFICATION_NOTE,
        "honesty_note": (
            "以上仅为 dry-run 脚本草案与操作清单，未在本机执行；"
            f"「{VERIFICATION_NOTE}」：COM 调用签名/返回值/授权需在装有 SolidWorks 的 Windows 真机上逐项核对。"
        ),
    }


class SolidWorksBridge:
    """SolidWorks COM 桥接适配器（延迟导入 pywin32，默认只生成 dry-run 草案）。"""

    target = TARGET
    prog_id = PROG_ID
    supported_actions = SUPPORTED_ACTIONS

    def __init__(
        self,
        *,
        platform_name: str | None = None,
        module_probe: ModuleProbe | None = None,
        registry_probe: RegistryProbe | None = None,
        process_probe: ProcessProbe | None = None,
        connect: ConnectFn | None = None,
    ) -> None:
        self._platform_name = platform_name
        self._module_probe = module_probe
        self._registry_probe = registry_probe
        self._process_probe = process_probe
        self._connect_fn = connect

    # -- probe ------------------------------------------------------------
    def capability(self) -> BridgeCapability:
        return probe_capability(
            TARGET,
            platform_name=self._platform_name,
            module_probe=self._module_probe,
            registry_probe=self._registry_probe,
            process_probe=self._process_probe,
        )

    # -- COM connection (lazy import only when actually executing) --------
    def _connect(self) -> Any:
        if self._connect_fn is not None:
            return self._connect_fn(self.prog_id)
        # 延迟导入：只有真正执行（非 dry-run、已授权、探测可用）才会走到这里。
        win32com_client = importlib.import_module("win32com.client")
        return win32com_client.Dispatch(self.prog_id)

    # -- real COM operations (unverified on a real SolidWorks machine) ----
    def _com_import_step(self, source_path: str, output_path: str | None) -> dict[str, Any]:
        calls = [f"Dispatch:{self.prog_id}"]
        app = self._connect()
        errors = 0
        doc = app.LoadFile4(str(source_path), "", None, errors)
        calls.append("LoadFile4")
        if doc is None:
            raise RuntimeError(f"LoadFile4 returned None (errors={errors})")
        saved_result: Any = None
        if output_path:
            saved_result = doc.SaveAs3(str(output_path), 0, 2)
            calls.append("SaveAs3")
            if isinstance(saved_result, int) and not isinstance(saved_result, bool) and saved_result != 0:
                raise RuntimeError(f"SaveAs3 returned non-zero status {saved_result}")
        return {
            "api_calls": calls,
            "load_errors": errors,
            "saved_result": saved_result,
            "note": f"COM 调用已返回；行为「{VERIFICATION_NOTE}」",
        }

    def _com_open_native(self, source_path: str) -> tuple[Any, list[str]]:
        calls = [f"Dispatch:{self.prog_id}"]
        app = self._connect()
        errors = 0
        warnings = 0
        doc = app.OpenDoc6(str(source_path), 3, 1, "", errors, warnings)
        calls.append("OpenDoc6")
        if doc is None:
            raise RuntimeError(f"OpenDoc6 returned None (errors={errors}, warnings={warnings})")
        return doc, calls

    def _com_open_drawing(self, source_path: str) -> dict[str, Any]:
        _doc, calls = self._com_open_native(source_path)
        return {"api_calls": calls, "note": f"COM 调用已返回；行为「{VERIFICATION_NOTE}」"}

    def _com_export_pdf(self, source_path: str, output_path: str) -> dict[str, Any]:
        doc, calls = self._com_open_native(source_path)
        saved_result = doc.SaveAs3(str(output_path), 0, 2)
        calls.append("SaveAs3")
        if isinstance(saved_result, int) and not isinstance(saved_result, bool) and saved_result != 0:
            raise RuntimeError(f"SaveAs3 returned non-zero status {saved_result}")
        return {
            "api_calls": calls,
            "saved_result": saved_result,
            "note": f"COM 调用已返回；行为「{VERIFICATION_NOTE}」",
        }

    # -- unified execute ---------------------------------------------------
    def execute(self, request: BridgeJobRequest | dict[str, Any], *, allow_execute: bool = False) -> BridgeJobResult:
        """按请求执行：probe → 探测；dry_run → 草案；其余 fail-closed。"""
        req = request if isinstance(request, BridgeJobRequest) else BridgeJobRequest.from_dict(request)

        if req.action == "probe":
            cap = self.capability()
            return BridgeJobResult(
                job_id=req.job_id,
                target=req.target,
                action=req.action,
                status="ok",
                executed=False,
                dry_run=True,
                error_code=None,
                error_message=None,
                reasons=[],
                details={"capability": cap.to_dict()},
                honesty_note=cap.honesty_note,
                requires_real_machine_verification=True,
            )

        if req.action not in SUPPORTED_ACTIONS:
            supported_list = list(SUPPORTED_ACTIONS)
            return unavailable_result(
                req,
                reasons=[REASON_ACTION_NOT_SUPPORTED],
                error_code="UNSUPPORTED_ACTION_FOR_TARGET",
                message=f"SolidWorks 适配器不支持 action {req.action!r}；支持 {supported_list}",
                details={"supported_actions": supported_list},
            )

        if req.dry_run:
            plan = generate_solidworks_macro(
                req.action,
                source_path=req.source_path or "",
                output_path=req.output_path,
                parameters=req.parameters,
            )
            return planned_result(req, script_plan=plan)

        # 非 dry-run：必须显式授权，然后要求本机探测可用，否则 fail-closed。
        if not allow_execute:
            return unavailable_result(
                req,
                reasons=[REASON_EXECUTION_NOT_AUTHORIZED],
                error_code="BRIDGE_DISABLED",
                message="未授权执行（allow_execute=False）：只允许 dry-run 草案，不驱动 SolidWorks。",
            )

        cap = self.capability()
        if not cap.available:
            return unavailable_result(
                req,
                reasons=list(cap.reasons) or ["bridge_unavailable"],
                error_code=reason_to_error_code(cap.reasons[0]) if cap.reasons else "BRIDGE_UNAVAILABLE",
                message="本机 SolidWorks COM 不可用："
                + (", ".join(cap.reasons) if cap.reasons else "unknown"),
                details={"capability": cap.to_dict()},
                honesty_note=cap.honesty_note,
            )

        try:
            if req.action == "import_step":
                out = self._com_import_step(str(req.source_path), req.output_path)
            elif req.action == "open_drawing":
                out = self._com_open_drawing(str(req.source_path))
            else:  # export_pdf
                out = self._com_export_pdf(str(req.source_path), str(req.output_path))
        except Exception as exc:  # noqa: BLE001 - 任何 COM 异常都诚实失败
            return BridgeJobResult(
                job_id=req.job_id,
                target=req.target,
                action=req.action,
                status="error",
                executed=False,
                dry_run=False,
                error_code="COM_ERROR",
                error_message=f"{type(exc).__name__}: {exc}",
                reasons=[REASON_COM_ERROR],
                details={
                    "side_effects_uncertain": True,
                    "capability": cap.to_dict(),
                    "note": "COM 调用抛出异常：无法确认是否已产生部分副作用，按失败上报。",
                },
                honesty_note="COM 调用失败（零假成功）；请检查 SolidWorks 版本/许可/文件路径。",
                requires_real_machine_verification=True,
            )

        return BridgeJobResult(
            job_id=req.job_id,
            target=req.target,
            action=req.action,
            status="ok",
            executed=True,
            dry_run=False,
            error_code=None,
            error_message=None,
            reasons=[],
            details={"capability": cap.to_dict(), **out},
            honesty_note=f"已通过 COM 调用本机 SolidWorks（{self.prog_id}）；真实机器行为仍需按「{VERIFICATION_NOTE}」核对。",
            requires_real_machine_verification=True,
        )


__all__ = [
    "PROG_ID",
    "SCRIPT_ACTIONS",
    "SUPPORTED_ACTIONS",
    "SolidWorksBridge",
    "VERIFICATION_NOTE",
    "generate_solidworks_macro",
]
