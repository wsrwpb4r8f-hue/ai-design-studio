"""AutoCAD COM 桥接适配器（Phase 4 第一棒）。

* **dry-run 优先**：``generate_autocad_script()`` 生成纯标准 AutoCAD 命令的
  ``.scr`` 脚本草案（Open / Zoom / -PLOT），dry-run 可逐行审阅，明确标注
  「需本机 AutoCAD 真机验证」，永远 ``executed=False, dry_run=True``；
* **真实 COM 路径**：仅在 Windows + ``pywin32`` + 已确认安装 AutoCAD 且调用方
  显式 ``allow_execute=True, dry_run=False`` 时，才延迟
  ``importlib.import_module("win32com.client")`` 并 ``Dispatch("AutoCAD.Application")``；
* **诚实边界**：AutoCAD 原生不支持 STEP 导入 → ``import_step`` 直接
  ``status="unavailable"`` / ``UNSUPPORTED_ACTION_FOR_TARGET``；
* **默认禁用任意脚本**：``batch_script`` 只允许 dry-run 的 ``.scr`` 草案，
  任何真实脚本执行一律 fail-closed（``SCRIPT_EXECUTION_DISABLED``）。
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
    REASON_BATCH_SCRIPT_DISABLED,
    REASON_COM_ERROR,
    REASON_EXECUTION_NOT_AUTHORIZED,
    planned_result,
    reason_to_error_code,
    unavailable_result,
    validate_parameters,
    validate_script_safe_path,
)

TARGET = "autocad"
PROG_ID = PROG_IDS[TARGET]
SUPPORTED_ACTIONS: tuple[str, ...] = ("probe", "open_drawing", "export_pdf")
SCRIPT_ACTIONS: tuple[str, ...] = ("open_drawing", "export_pdf", "batch_script")
VERIFICATION_NOTE = "需本机 AutoCAD 真机验证"

ConnectFn = Callable[[str], Any]

# 纯标准 AutoCAD 命令（.scr 每行一个输入；`;` 起始为注释）。
# -PLOT 的提示序列随 AutoCAD 版本略有差异，本序列是待核对的草案。
_PLOT_CMD_SEQUENCE: tuple[str, ...] = (
    "_.-PLOT",
    "_Y",
    "Model",
    "",  # 页面设置名（回车=无）
    "DWG To PDF.pc3",
    "ISO full bleed A3 (420.00 x 297.00 MM)",
    "_Millimeters",
    "_Landscape",
    "_No",
    "_Extents",
    "_Fit",
    "_Center",
    "_Yes",
    "acad.ctb",
    "_Yes",
    "_No",
    "_No",
    "_No",
    "_No",
    "_Yes",
)


def _scr_quote(value: str) -> str:
    # validate_script_safe_path 已拒绝双引号/分号/控制字符，这里只需加外层引号。
    return '"' + value + '"'


def generate_autocad_script(
    action: str,
    *,
    source_path: str,
    output_path: str | None = None,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """生成 AutoCAD ``.scr`` dry-run 命令脚本 + 操作清单（不执行）。"""
    if action not in SCRIPT_ACTIONS:
        raise BridgeProtocolError(
            "UNSUPPORTED_ACTION_FOR_TARGET",
            f"AutoCAD dry-run 脚本只支持 {list(SCRIPT_ACTIONS)}，收到 {action!r}",
            field="action",
            supported_actions=list(SCRIPT_ACTIONS),
        )
    src = validate_script_safe_path(source_path, field_name="source_path")
    out = validate_script_safe_path(output_path, field_name="output_path") if output_path else None
    params = validate_parameters(parameters)
    if action == "export_pdf" and not out:
        raise BridgeProtocolError("INVALID_REQUEST", "export_pdf requires output_path", field="output_path")
    params_note = (
        ", ".join(f"{k}={params[k]!r}" for k in sorted(params)) if params else "(none)"
    )

    steps: list[str] = [
        f"关闭文件对话框 FILEDIA 0（脚本模式，避免弹窗阻塞）",
        f"标准命令 _.OPEN 打开图纸：{src}",
        "标准命令 _.ZOOM _E 缩放到全图",
    ]
    commands: list[str] = ["FILEDIA", "_.OPEN", "_.ZOOM"]

    lines: list[str] = [
        "; AI Design Studio - AutoCAD bridge DRY-RUN command script (.scr)",
        "; REQUIRES REAL AUTOCAD MACHINE VERIFICATION - NOT EXECUTED IN SANDBOX/CI",
        f"; action: {action}",
        f"; parameters (review only, not embedded): {params_note}",
        "; NOTE: -PLOT prompt order can differ between AutoCAD versions; verify line by line on the real machine.",
        "FILEDIA 0",
        f"_.OPEN {_scr_quote(src)}",
        "_.ZOOM _E",
    ]

    if action == "export_pdf":
        assert out is not None
        steps.append(f"标准命令 _. -PLOT 输出 PDF（DWG To PDF.pc3 / ISO A3 / Extents / Fit / Center）：{out}")
        steps.append("真机核对：打印机名/纸张名/打印样式表 acad.ctb 在本机 AutoCAD 是否存在，PDF 页数与字体是否正常")
        commands.append("_.-PLOT")
        plot = list(_PLOT_CMD_SEQUENCE)
        # 最后一步 "Write the plot to a file" 之后填写输出的 PDF 文件名。
        plot.append(_scr_quote(out))
        plot.extend(["_No", "_Yes"])  # 不保存页面设置；确认绘图
        lines.extend(plot)
    elif action == "batch_script":
        steps.append("这是批处理脚本模板草案：只包含打开+缩放；任何命令增改都需人工审阅并在真机验证")
        steps.append("提示：batch_script 的真实执行在本项目中默认禁用（SCRIPT_EXECUTION_DISABLED）")
    else:  # open_drawing
        steps.append("真机核对：DXF/DWG 打开后单位/图层/中文字体显示（本草案未验证）")

    lines.append("FILEDIA 1")
    commands.append("FILEDIA")
    script_text = "\n".join(lines) + "\n"

    return {
        "target": TARGET,
        "action": action,
        "language": "autocad-scr",
        "extension": ".scr",
        "scripts": {"scr": script_text},
        "commands": commands,
        "steps": steps,
        "source_path": src,
        "output_path": out,
        "parameters_review": params,
        "dry_run": True,
        "executed": False,
        "requires_real_machine_verification": True,
        "verification_note": VERIFICATION_NOTE,
        "honesty_note": (
            "以上仅为 dry-run `.scr` 命令草案与操作清单，未在本机执行；"
            f"「{VERIFICATION_NOTE}」：命令提示序列/打印机名/字体需在装有 AutoCAD 的 Windows 真机上逐行核对。"
        ),
    }


class AutoCADBridge:
    """AutoCAD COM 桥接适配器（延迟导入 pywin32，默认只生成 dry-run .scr 草案）。"""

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

    def capability(self) -> BridgeCapability:
        return probe_capability(
            TARGET,
            platform_name=self._platform_name,
            module_probe=self._module_probe,
            registry_probe=self._registry_probe,
            process_probe=self._process_probe,
        )

    def _connect(self) -> Any:
        if self._connect_fn is not None:
            return self._connect_fn(self.prog_id)
        # 延迟导入：只有真正执行（非 dry-run、已授权、探测可用）才会走到这里。
        win32com_client = importlib.import_module("win32com.client")
        return win32com_client.Dispatch(self.prog_id)

    # -- real COM operations (unverified on a real AutoCAD machine) --------
    def _com_open_drawing(self, source_path: str) -> dict[str, Any]:
        calls = [f"Dispatch:{self.prog_id}"]
        app = self._connect()
        docs = app.Documents
        doc = docs.Open(str(source_path))
        calls.append("Documents.Open")
        if doc is None:
            raise RuntimeError("Documents.Open returned None")
        zoom = getattr(app, "ZoomExtents", None)
        if callable(zoom):
            zoom()
            calls.append("ZoomExtents")
        return {"api_calls": calls, "note": f"COM 调用已返回；行为「{VERIFICATION_NOTE}」"}

    def _com_export_pdf(self, source_path: str, output_path: str) -> dict[str, Any]:
        calls = [f"Dispatch:{self.prog_id}"]
        app = self._connect()
        docs = app.Documents
        doc = docs.Open(str(source_path))
        calls.append("Documents.Open")
        if doc is None:
            raise RuntimeError("Documents.Open returned None")
        ok = doc.Plot.PlotToFile(str(output_path))
        calls.append("Plot.PlotToFile")
        if ok is False:
            raise RuntimeError("Plot.PlotToFile returned False")
        return {"api_calls": calls, "plot_result": ok, "note": f"COM 调用已返回；行为「{VERIFICATION_NOTE}」"}

    # -- unified execute ---------------------------------------------------
    def execute(self, request: BridgeJobRequest | dict[str, Any], *, allow_execute: bool = False) -> BridgeJobResult:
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

        if req.action == "import_step":
            return unavailable_result(
                req,
                reasons=[REASON_ACTION_NOT_SUPPORTED],
                error_code="UNSUPPORTED_ACTION_FOR_TARGET",
                message="AutoCAD 原生不支持 STEP 导入；请使用 solidworks 目标，或先由本仓库导出 DXF 后用 open_drawing。",
                details={"supported_actions": list(SUPPORTED_ACTIONS)},
            )

        if req.action not in SUPPORTED_ACTIONS and req.action != "batch_script":
            return unavailable_result(
                req,
                reasons=[REASON_ACTION_NOT_SUPPORTED],
                error_code="UNSUPPORTED_ACTION_FOR_TARGET",
                message=f"AutoCAD 适配器不支持 action {req.action!r}；支持 {list(SUPPORTED_ACTIONS)}（及 batch_script dry-run 草案）",
                details={"supported_actions": list(SUPPORTED_ACTIONS)},
            )

        if req.dry_run:
            plan = generate_autocad_script(
                req.action,
                source_path=req.source_path or "",
                output_path=req.output_path,
                parameters=req.parameters,
            )
            return planned_result(req, script_plan=plan)

        # 非 dry-run：batch_script 永远 fail-closed（默认禁用任意脚本执行）。
        if req.action == "batch_script":
            return unavailable_result(
                req,
                reasons=[REASON_BATCH_SCRIPT_DISABLED],
                error_code="SCRIPT_EXECUTION_DISABLED",
                message="任意脚本批处理（batch_script）默认禁用且本阶段未实现真实执行；只提供 dry-run .scr 草案审阅。",
                details={"script_execution_default": "disabled", "dry_run_available": True},
            )

        if not allow_execute:
            return unavailable_result(
                req,
                reasons=[REASON_EXECUTION_NOT_AUTHORIZED],
                error_code="BRIDGE_DISABLED",
                message="未授权执行（allow_execute=False）：只允许 dry-run 草案，不驱动 AutoCAD。",
            )

        cap = self.capability()
        if not cap.available:
            return unavailable_result(
                req,
                reasons=list(cap.reasons) or ["bridge_unavailable"],
                error_code=reason_to_error_code(cap.reasons[0]) if cap.reasons else "BRIDGE_UNAVAILABLE",
                message="本机 AutoCAD COM 不可用：" + (", ".join(cap.reasons) if cap.reasons else "unknown"),
                details={"capability": cap.to_dict()},
                honesty_note=cap.honesty_note,
            )

        try:
            if req.action == "open_drawing":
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
                honesty_note="COM 调用失败（零假成功）；请检查 AutoCAD 版本/许可/文件路径。",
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
            honesty_note=f"已通过 COM 调用本机 AutoCAD（{self.prog_id}）；真实机器行为仍需按「{VERIFICATION_NOTE}」核对。",
            requires_real_machine_verification=True,
        )


__all__ = [
    "PROG_ID",
    "SCRIPT_ACTIONS",
    "SUPPORTED_ACTIONS",
    "AutoCADBridge",
    "VERIFICATION_NOTE",
    "generate_autocad_script",
]
