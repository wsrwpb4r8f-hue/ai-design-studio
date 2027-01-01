"""HTTP API for Phase 4 第一棒：SolidWorks / AutoCAD Local Agent 桥接框架。

Mounted by ``ais.server.create_app`` under ``/api/v2/bridge`` (3 endpoints):

  GET  /api/v2/bridge/status
       本机环境诚实探测（平台 / pywin32 / comtypes / 注册表 ProgID / 进程），
       SolidWorks 与 AutoCAD 各自 ``available`` 与 ``reasons[]``，``agent_enabled=false``，
       ``honesty_note``。绝不启动任何 CAD。

  POST /api/v2/bridge/plan
       生成可下载/可审阅的 **dry-run 桥接计划**（针对已有 STEP / DXF / DWG 文件或项目版本）：
       SolidWorks 导入/导出操作清单 + VBA/Python 脚本草案，或 AutoCAD ``.scr`` 脚本预览；
       响应永远 ``executed=false, dry_run=true``。``?download=1`` 返回 text/plain 附件。

  POST /api/v2/bridge/export-bundle
       一键导出 dry-run 脚本包（内存流式 .zip，永不执行任何 CAD）：
       SolidWorks → plan.txt + solidworks_macro.bas + solidworks_com.py + README_BRIDGE.txt；
       AutoCAD → plan.txt + autocad_batch.scr（纯 ASCII）+ README_BRIDGE.txt。
       脚本内用 ``<SOURCE_PATH>`` / ``<OUTPUT_PATH>`` 占位符替代本机绝对路径
       （零 token/密钥/本机绝对路径泄露），README_BRIDGE.txt 标明「dry-run 草案，需本机真机验证」。

  POST /api/v2/bridge/execute
       默认 fail-closed：``403 BRIDGE_DISABLED``；即使打开执行开关，在非 Windows /
       无 pywin32 / 未安装 CAD 的本机也只会 ``503 BRIDGE_UNAVAILABLE``（附真实原因）。
       ``batch_script`` 真实执行固定 ``403 SCRIPT_EXECUTION_DISABLED``。零假成功。

错误响应格式与 Phase 2/3 保持一致：``{"ok": false, "executed": false, "dry_run": true,
"error": {"code": ..., "message": ..., ...}}``。
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ais.bridge.agent_server import AGENT_ROUTES, ALLOWED_PARAMETER_KEYS, LOOPBACK_HOST
from ais.bridge.autocad import AutoCADBridge, generate_autocad_script
from ais.bridge.probe import probe_all, probe_capability
from ais.bridge.protocol import (
    BridgeJobRequest,
    BridgeProtocolError,
    BRIDGE_ACTIONS,
    CAD_TARGETS,
    error_http_status,
    validate_parameters,
    validate_path_text,
)
from ais.bridge.solidworks import SolidWorksBridge, generate_solidworks_macro

MODULE_NAME = "cad_bridge"
HONESTY_NOTE = (
    "本接口只做本机环境诚实探测与 dry-run 计划生成；非 Windows / 无 pywin32 / 未安装 CAD 时"
    "不会假装驱动 SolidWorks 或 AutoCAD（available=false 且 reasons[] 为真实原因）。"
    "COM 适配器与脚本草案均需在装有对应软件的 Windows 真机上验证；"
    "SolidWorks / AutoCAD 为闭源商业软件，使用须遵守用户本机许可。"
)

PLAN_ACTIONS_BY_TARGET: dict[str, tuple[str, ...]] = {
    "solidworks": ("import_step", "export_pdf", "open_drawing"),
    "autocad": ("open_drawing", "export_pdf", "batch_script"),
}

ALLOWED_SOURCE_EXT: dict[tuple[str, str], frozenset[str]] = {
    ("solidworks", "import_step"): frozenset({".step", ".stp"}),
    ("solidworks", "export_pdf"): frozenset({".step", ".stp", ".sldprt", ".slddrw"}),
    ("solidworks", "open_drawing"): frozenset({".step", ".stp", ".sldprt", ".slddrw"}),
    ("autocad", "open_drawing"): frozenset({".dxf", ".dwg"}),
    ("autocad", "export_pdf"): frozenset({".dxf", ".dwg"}),
    ("autocad", "batch_script"): frozenset({".dxf", ".dwg"}),
}

STEP_SUFFIXES = frozenset({".step", ".stp"})
DRAWING_SUFFIXES = frozenset({".dxf", ".dwg"})
_OUTPUT_NAME_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _error(
    status_code: int,
    code: str,
    message: str,
    **extra: Any,
) -> JSONResponse:
    err: dict[str, Any] = {"code": code, "message": message}
    if extra:
        err.update(extra)
    return JSONResponse(
        status_code=status_code,
        content={"ok": False, "executed": False, "dry_run": True, "error": err},
    )


def _protocol_error(exc: BridgeProtocolError) -> JSONResponse:
    return JSONResponse(
        status_code=error_http_status(exc.code),
        content={
            "ok": False,
            "executed": False,
            "dry_run": True,
            "error": {**exc.to_dict()},
        },
    )


class BridgePlanIn(BaseModel):
    target: str = Field(min_length=1, max_length=32)
    action: str | None = Field(default=None, max_length=32)
    actions: list[str] | None = Field(default=None, max_length=8)
    project_id: str | None = Field(default=None, max_length=64)
    version: int | None = None
    step_path: str | None = Field(default=None, max_length=1024)
    source_path: str | None = Field(default=None, max_length=1024)
    output_path: str | None = Field(default=None, max_length=1024)
    parameters: dict[str, Any] = Field(default_factory=dict)


class BridgeExecuteIn(BaseModel):
    target: str = Field(min_length=1, max_length=32)
    action: str = Field(min_length=1, max_length=32)
    job_id: str | None = Field(default=None, max_length=64)
    source_path: str | None = Field(default=None, max_length=1024)
    output_path: str | None = Field(default=None, max_length=1024)
    project_id: str | None = Field(default=None, max_length=64)
    version: int | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    dry_run: bool = False


def _get_probe_report(request: Request) -> dict[str, Any]:
    provider = getattr(request.app.state, "bridge_probe_provider", None)
    if callable(provider):
        report = provider()
        if isinstance(report, dict) and "targets" in report:
            return report
    return probe_all()


def _capability_from_report(report: dict[str, Any], target: str) -> dict[str, Any]:
    targets = report.get("targets") if isinstance(report, dict) else None
    if isinstance(targets, dict) and isinstance(targets.get(target), dict):
        return targets[target]
    return probe_capability(target).to_dict()


def _sha256_and_size(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _source_signature(path: Path, suffix: str) -> tuple[str | None, bool]:
    """只做文件头签名检查（不解析几何）：返回 (signature_checked, ok)。"""
    try:
        with path.open("rb") as fh:
            head = fh.read(4096)
    except Exception:
        return None, True
    if suffix in STEP_SUFFIXES:
        return "step_header_iso_10303_21", b"ISO-10303-21" in head
    if suffix == ".dxf":
        return "dxf_section_header", (b"SECTION" in head.upper())
    if suffix == ".dwg":
        return "dwg_ac10_magic", head.startswith(b"AC10")
    return None, True


def _resolve_source(
    request: Request, payload: BridgePlanIn
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    ref_given = payload.project_id is not None or payload.version is not None
    if payload.step_path is not None and payload.source_path is not None:
        return None, _error(422, "INVALID_REQUEST", "step_path 与 source_path 只能提供其一")
    explicit_path = payload.step_path if payload.step_path is not None else payload.source_path
    path_given = explicit_path is not None
    if ref_given and path_given:
        return None, _error(422, "INVALID_REQUEST", "provide either project_id+version or a file path, not both")

    if not ref_given and not path_given:
        return None, _error(
            422,
            "MISSING_GEOMETRY_INPUT",
            "请提供 project_id+version，或 step_path / source_path（现有 STEP 或 DXF/DWG 文件）。",
        )

    source: dict[str, Any] = {}
    if ref_given:
        if not payload.project_id or payload.version is None:
            return None, _error(422, "INVALID_PROJECT_REFERENCE", "project_id 和 version 必须同时提供")
        store = getattr(request.app.state, "store", None)
        if store is None:
            return None, _error(503, "STORE_UNAVAILABLE", "project store is not configured")
        pid = str(payload.project_id)
        if not store.project_exists(pid):
            return None, _error(404, "PROJECT_NOT_FOUND", f"project {pid!r} not found")
        try:
            v = int(payload.version)
        except Exception:
            return None, _error(422, "INVALID_PROJECT_REFERENCE", f"invalid version {payload.version!r}")
        if v < 1 or not store.version_exists(pid, v):
            return None, _error(404, "VERSION_NOT_FOUND", f"version v{v} not found in project {pid!r}")
        try:
            step_p = store.artifact_path(pid, v, "step")
        except ValueError as exc:  # pragma: no cover - whitelisted kind, defensive
            return None, _error(400, "INVALID_ARTIFACT_REQUEST", str(exc))
        if not step_p.is_file():
            return None, _error(
                404,
                "GEOMETRY_NOT_FOUND",
                f"project {pid!r} version v{v} has no stored part.step artifact",
            )
        path = step_p
        source.update({"kind": "project_version", "project_id": pid, "version": v})
    else:
        assert explicit_path is not None
        try:
            validate_path_text(explicit_path, field_name="source_path")
        except BridgeProtocolError as exc:
            return None, _protocol_error(exc)
        path = Path(explicit_path)
        if not path.exists() or not path.is_file():
            return None, _error(404, "FILE_NOT_FOUND", f"source file not found: {explicit_path}")
        source.update({"kind": "file"})

    suffix = path.suffix.lower()
    sig_name, sig_ok = _source_signature(path, suffix)
    if not sig_ok:
        return None, _error(
            422,
            "INVALID_SOURCE_FILE",
            f"source file failed {sig_name} signature check: {path.name}",
        )
    digest, size = _sha256_and_size(path)
    source.update(
        {
            "path": str(path),
            "filename": path.name,
            "suffix": suffix,
            "size_bytes": size,
            "sha256": digest,
            "signature_checked": sig_name,
            "geometry_verified": False,
            "note": "计划阶段只做存在性与文件头签名检查，未解析/建模验证几何。",
        }
    )
    return source, None


def _resolve_actions(
    target: str, payload: BridgePlanIn, suffix: str
) -> tuple[list[str] | None, JSONResponse | None]:
    if payload.action is not None and payload.actions is not None:
        return None, _error(422, "INVALID_REQUEST", "action 与 actions 只能提供其一")
    if payload.action is not None:
        actions = [payload.action]
    elif payload.actions is not None:
        actions = list(payload.actions)
        if not actions:
            return None, _error(422, "INVALID_ACTION", "actions must not be empty")
    else:
        if target == "solidworks":
            actions = ["import_step", "export_pdf"] if suffix in STEP_SUFFIXES else ["open_drawing", "export_pdf"]
        else:
            actions = ["open_drawing", "export_pdf"]

    allowed_plan_actions = PLAN_ACTIONS_BY_TARGET[target]
    for act in actions:
        if act == "probe":
            return None, _error(422, "INVALID_ACTION", "action 'probe' 只用于 GET /api/v2/bridge/status，不生成计划")
        if act not in BRIDGE_ACTIONS:
            return None, _error(422, "INVALID_ACTION", f"action must be one of {list(BRIDGE_ACTIONS)}, got {act!r}")
        if act not in allowed_plan_actions:
            return None, _error(
                422,
                "UNSUPPORTED_ACTION_FOR_TARGET",
                f"target {target!r} 不支持计划动作 {act!r}；支持 {list(allowed_plan_actions)}",
                supported_actions=list(allowed_plan_actions),
            )
    if len(set(actions)) != len(actions):
        return None, _error(422, "INVALID_REQUEST", "actions must not contain duplicates")
    return actions, None


def _default_output_path(target: str, action: str, source: dict[str, Any]) -> str | None:
    src_path = Path(source["path"])
    if action == "import_step" and target == "solidworks":
        return str(src_path.with_suffix(".sldprt"))
    if action == "export_pdf":
        return str(src_path.with_suffix(".pdf"))
    return None


def _download_filename(target: str, source: dict[str, Any], actions: list[str]) -> str:
    stem = _OUTPUT_NAME_SAFE_RE.sub("_", Path(source["filename"]).stem)[:48] or "source"
    act = "-".join(actions)[:48]
    return f"bridge_plan_{target}_{stem}_{act}.txt".replace(" ", "_")


def _render_plan_text(plan_doc: dict[str, Any]) -> str:
    src = plan_doc["source"]
    lines: list[str] = [
        "# AI Design Studio — CAD Bridge dry-run plan",
        f"target: {plan_doc['target']}",
        "executed: false",
        "dry_run: true",
        "requires_real_machine_verification: true",
        f"source.kind: {src['kind']}",
        f"source.path: {src['path']}",
        f"source.size_bytes: {src['size_bytes']}",
        f"source.sha256: {src['sha256']}",
        f"source.signature_checked: {src.get('signature_checked')}",
        f"source.geometry_verified: false",
        f"machine_capability_available: {str(plan_doc['machine_can_execute']).lower()}",
        f"blocked_reasons: {', '.join(plan_doc['blocked_reasons']) if plan_doc['blocked_reasons'] else '(none)'}",
        f"honesty_note: {plan_doc['honesty_note']}",
        "",
    ]
    for idx, op in enumerate(plan_doc["operations"], start=1):
        plan = op["plan"]
        lines.append(f"## Operation {idx}/{len(plan_doc['operations'])}: {op['action']}")
        lines.append(f"requires_real_machine_verification: true ({plan['verification_note']})")
        lines.append("steps:")
        for i, step in enumerate(plan["steps"], start=1):
            lines.append(f"  {i}. {step}")
        if plan.get("api_calls"):
            lines.append(f"api_calls: {', '.join(plan['api_calls'])}")
        if plan.get("commands"):
            lines.append(f"commands: {', '.join(plan['commands'])}")
        for lang, script in plan["scripts"].items():
            fence = "vba" if lang == "vba" else ("python" if lang == "python" else "text")
            lines.append("")
            lines.append(f"### {lang} script draft")
            lines.append(f"```{fence}")
            lines.append(script.rstrip("\n"))
            lines.append("```")
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def _build_plan_doc(
    request: Request, payload: BridgePlanIn
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """校验入参 + 生成 dry-run 桥接计划文档（/plan 与 /export-bundle 共用，零执行）。"""
    if payload.target not in CAD_TARGETS:
        return None, _error(422, "INVALID_TARGET", f"target must be one of {list(CAD_TARGETS)}, got {payload.target!r}")

    source, err = _resolve_source(request, payload)
    if err is not None:
        return None, err
    assert source is not None
    suffix = source["suffix"]

    # 目标级源文件兼容性（诚实拒绝：AutoCAD 不能原生打开 STEP）
    if payload.target == "autocad" and suffix in STEP_SUFFIXES:
        return None, _error(
            422,
            "UNSUPPORTED_SOURCE_FOR_TARGET",
            "AutoCAD 无法原生打开 STEP；请提供 .dxf/.dwg 图纸文件（可先用本仓库 Phase 2b 导出 DXF），或选择 target='solidworks'。",
        )

    actions, err = _resolve_actions(payload.target, payload, suffix)
    if err is not None:
        return None, err
    assert actions is not None

    for act in actions:
        allowed = ALLOWED_SOURCE_EXT.get((payload.target, act), frozenset())
        if suffix not in allowed:
            return None, _error(
                422,
                "INVALID_FILE_TYPE",
                f"target {payload.target!r} action {act!r} 需要源文件扩展名 {sorted(allowed)}，实际 {suffix or '(none)'!r}",
            )

    # 输出路径校验（可选；export_pdf 未给时用建议值，不写盘）
    explicit_output = payload.output_path
    explicit_out_suffix: str | None = None
    if explicit_output is not None:
        try:
            validate_path_text(explicit_output, field_name="output_path")
        except BridgeProtocolError as exc:
            return None, _protocol_error(exc)
        explicit_out_suffix = Path(explicit_output).suffix.lower()
        allowed_out_suffixes: set[str] = set()
        if "export_pdf" in actions:
            allowed_out_suffixes.add(".pdf")
        if "import_step" in actions:
            allowed_out_suffixes.add(".sldprt")
        if allowed_out_suffixes and explicit_out_suffix not in allowed_out_suffixes:
            return None, _error(
                422,
                "INVALID_FILE_TYPE",
                f"output_path suffix must be one of {sorted(allowed_out_suffixes)} for actions {actions}, got {explicit_output!r}",
            )

    report = _get_probe_report(request)
    capability = _capability_from_report(report, payload.target)
    blocked_reasons = list(capability.get("reasons") or [])

    operations: list[dict[str, Any]] = []
    for act in actions:
        allowed_params = ALLOWED_PARAMETER_KEYS.get((payload.target, act), frozenset())
        try:
            params = validate_parameters(payload.parameters, allowed_keys=allowed_params)
        except BridgeProtocolError as exc:
            return None, _protocol_error(exc)
        if explicit_output is not None and (
            (act == "export_pdf" and explicit_out_suffix == ".pdf")
            or (act == "import_step" and explicit_out_suffix == ".sldprt")
        ):
            out_path: str | None = explicit_output
        else:
            out_path = _default_output_path(payload.target, act, source)
        try:
            if payload.target == "solidworks":
                plan = generate_solidworks_macro(
                    act,
                    source_path=source["path"],
                    output_path=out_path,
                    parameters=params,
                )
                primary = plan["scripts"]["vba"]
            else:
                plan = generate_autocad_script(
                    act,
                    source_path=source["path"],
                    output_path=out_path,
                    parameters=params,
                )
                primary = plan["scripts"]["scr"]
        except BridgeProtocolError as exc:
            return None, _protocol_error(exc)
        operations.append(
            {
                "action": act,
                "language": plan["language"],
                "primary_script": primary,
                "scripts": plan["scripts"],
                "steps": plan["steps"],
                "api_calls": plan.get("api_calls", []),
                "commands": plan.get("commands", []),
                "source_path": plan["source_path"],
                "output_path": plan["output_path"],
                "executed": False,
                "dry_run": True,
                "requires_real_machine_verification": True,
                "verification_note": plan["verification_note"],
                "honesty_note": plan["honesty_note"],
                "plan": plan,
            }
        )

    doc: dict[str, Any] = {
        "ok": True,
        "module": MODULE_NAME,
        "executed": False,
        "dry_run": True,
        "target": payload.target,
        "source": source,
        "capability": capability,
        "machine_can_execute": bool(capability.get("available")),
        "blocked_reasons": blocked_reasons,
        "operations": operations,
        "requires_real_machine_verification": True,
        "honesty_note": (
            "本响应只是 dry-run 桥接计划（executed=false, dry_run=true），没有打开/驱动任何 CAD；"
            "脚本为草案，需在装有对应软件的 Windows 真机上验证。"
        ),
    }
    fname = _download_filename(payload.target, source, actions)
    doc["download"] = {
        "filename": fname,
        "content_type": "text/plain; charset=utf-8",
        "query": "?download=1",
    }
    doc["plan_text"] = _render_plan_text(doc)
    return doc, None


# --------------------------------------------------------------------------- #
# export-bundle：内存流式 dry-run 脚本包 (.zip)
# --------------------------------------------------------------------------- #
BUNDLE_PLACEHOLDER_SOURCE = "<SOURCE_PATH>"
BUNDLE_PLACEHOLDER_OUTPUT = "<OUTPUT_PATH>"
BUNDLE_ENTRIES_BY_TARGET: dict[str, tuple[str, ...]] = {
    "solidworks": ("plan.txt", "solidworks_macro.bas", "solidworks_com.py", "README_BRIDGE.txt"),
    "autocad": ("plan.txt", "autocad_batch.scr", "README_BRIDGE.txt"),
}
BUNDLE_VERIFICATION_NOTE: dict[str, str] = {
    "solidworks": "dry-run 草案，需本机 SolidWorks 真机验证",
    "autocad": "dry-run 草案，需本机 AutoCAD 真机验证",
}
_ZIP_FIXED_DATETIME = (1980, 1, 1, 0, 0, 0)


def _path_replace_variants(raw: str) -> list[str]:
    """同一路径在脚本里可能出现的形式：原样 / Python repr 转义反斜杠。"""
    variants = [raw]
    if "\\" in raw:
        variants.append(raw.replace("\\", "\\\\"))
    return sorted({v for v in variants if v}, key=len, reverse=True)


def _sanitize_bundle_text(text: str, replacements: list[tuple[str, str]]) -> str:
    out = text
    for raw, placeholder in replacements:
        for variant in _path_replace_variants(raw):
            out = out.replace(variant, placeholder)
    return out


def _bundle_replacements(doc: dict[str, Any]) -> list[tuple[str, str]]:
    src = str(doc["source"]["path"])
    reps: list[tuple[str, str]] = [(src, BUNDLE_PLACEHOLDER_SOURCE)]
    seen = {src}
    for op in doc["operations"]:
        outp = op.get("output_path")
        if isinstance(outp, str) and outp and outp not in seen:
            seen.add(outp)
            reps.append((outp, BUNDLE_PLACEHOLDER_OUTPUT))
    return sorted(reps, key=lambda pair: len(pair[0]), reverse=True)


def _solidworks_vba_bundle(doc: dict[str, Any], replacements: list[tuple[str, str]]) -> str:
    src = doc["source"]
    lines: list[str] = [
        'Attribute VB_Name = "BridgeDryRun"',
        "' AI Design Studio - SolidWorks bridge DRY-RUN VBA bundle (.bas)",
        "' dry-run draft only; REQUIRES REAL SOLIDWORKS MACHINE VERIFICATION - NOT EXECUTED",
        "' target: solidworks",
        f"' source.filename: {src.get('filename', '')}",
        f"' source.sha256: {src.get('sha256', '')}",
        "' placeholders: <SOURCE_PATH> = absolute path of the source file on the real machine;",
        "'               <OUTPUT_PATH> = absolute output path on the real machine",
        "' Replace placeholders before running on a real Windows machine with SolidWorks + pywin32.",
        "' No pairing token, API key or local absolute path is embedded in this bundle.",
        "Option Explicit",
        "",
    ]
    total = len(doc["operations"])
    for idx, op in enumerate(doc["operations"], start=1):
        raw = op["scripts"]["vba"]
        body: list[str] = []
        started = False
        for ln in raw.splitlines():
            s = ln.strip()
            if not started:
                if not s or s.startswith("'") or s == "Option Explicit":
                    continue
                started = True
            body.append(ln)
        proc = f"Op{idx}_{op['action']}_Main"
        renamed: list[str] = []
        replaced_sub = False
        for ln in body:
            if not replaced_sub and ln.strip() == "Sub Main()":
                renamed.append(f"Sub {proc}()")
                replaced_sub = True
            else:
                renamed.append(ln)
        if not replaced_sub:
            raise BridgeProtocolError("INVALID_REQUEST", "SolidWorks VBA draft is missing Sub Main()")
        lines.append(f"' --- Operation {idx}/{total}: {op['action']} ---")
        lines.append("\n".join(renamed).strip("\n"))
        lines.append("")
    text = "\n".join(lines).rstrip("\n") + "\n"
    return _sanitize_bundle_text(text, replacements)


def _solidworks_python_bundle(doc: dict[str, Any], replacements: list[tuple[str, str]]) -> str:
    src = doc["source"]
    header: list[str] = [
        "# AI Design Studio - SolidWorks bridge DRY-RUN Python COM bundle",
        "# dry-run draft only; REQUIRES REAL SOLIDWORKS MACHINE VERIFICATION - NOT EXECUTED",
        "# target: solidworks",
        f"# source.filename: {src.get('filename', '')}",
        f"# source.sha256: {src.get('sha256', '')}",
        "# placeholders: <SOURCE_PATH> = absolute path of the source file on the real machine;",
        "#               <OUTPUT_PATH> = absolute output path on the real machine",
        "# Replace placeholders before running on a real Windows machine with SolidWorks + pywin32.",
        "# No pairing token, API key or local absolute path is embedded in this bundle.",
        "import win32com.client  # pywin32, Windows only",
        "",
        "",
    ]
    funcs: list[str] = []
    for idx, op in enumerate(doc["operations"], start=1):
        raw = op["scripts"]["python"]
        body: list[str] = []
        started = False
        for ln in raw.splitlines():
            s = ln.strip()
            if not started:
                if not s or s.startswith("#") or s.startswith("import win32com.client"):
                    continue
                started = True
            body.append(ln)
        fn = f"run_op{idx}_{op['action']}"
        block = [
            f"def {fn}():",
            f'    """dry-run draft for {op["action"]} (requires real SolidWorks machine verification)."""',
        ]
        if not body:
            block.append("    pass")
        for ln in body:
            block.append(("    " + ln) if ln.strip() else "")
        funcs.append("\n".join(block))
    text = "\n".join(header) + "\n" + "\n\n".join(funcs) + "\n"
    return _sanitize_bundle_text(text, replacements)


def _autocad_scr_bundle(doc: dict[str, Any], replacements: list[tuple[str, str]]) -> str:
    src = doc["source"]
    total = len(doc["operations"])
    actions = ", ".join(op["action"] for op in doc["operations"])
    lines: list[str] = [
        "; AI Design Studio - AutoCAD bridge DRY-RUN bundle (.scr) - NOT EXECUTED",
        "; REQUIRES REAL AUTOCAD MACHINE VERIFICATION",
        "; target: autocad",
        f"; source.sha256: {src.get('sha256', '')}",
        "; placeholders: <SOURCE_PATH> = absolute path of the source drawing on the real machine;",
        ";               <OUTPUT_PATH> = absolute output path on the real machine",
        f"; actions: {actions}",
        "; Replace placeholders before running on a real Windows machine with AutoCAD,",
        "; and verify each -PLOT prompt line against the installed AutoCAD version.",
        "; No pairing token, API key or local absolute path is embedded in this bundle.",
        "",
    ]
    for idx, op in enumerate(doc["operations"], start=1):
        raw = op["scripts"]["scr"]
        lines.append(f"; --- Operation {idx}/{total}: {op['action']} ---")
        for ln in raw.splitlines():
            s = ln.strip()
            if not s or s.startswith(";"):
                continue
            lines.append(ln)
        lines.append("")
    text = _sanitize_bundle_text("\n".join(lines).rstrip("\n") + "\n", replacements)
    if not text.isascii():
        raise BridgeProtocolError(
            "COMMAND_REJECTED",
            "AutoCAD .scr 脚本包必须为纯 ASCII；当前生成结果含非 ASCII 字符（请检查 parameters / 路径）。",
            field="target",
        )
    return text


def _bundle_plan_text(doc: dict[str, Any], replacements: list[tuple[str, str]]) -> str:
    header = "\n".join(
        [
            "# AI Design Studio — CAD Bridge dry-run 脚本包 / plan.txt",
            f"# bundle.target: {doc['target']}",
            f"# bundle.source.filename: {doc['source'].get('filename', '')}",
            "# bundle.placeholders: <SOURCE_PATH> = 源文件在真机上的绝对路径；"
            "<OUTPUT_PATH> = 输出文件在真机上的绝对路径",
            "# bundle.note: 本脚本包未执行任何 CAD；所有本机绝对路径已替换为占位符（不泄露本机路径）。",
            "",
        ]
    )
    return header + _sanitize_bundle_text(doc["plan_text"], replacements)


def _bundle_readme(doc: dict[str, Any], replacements: list[tuple[str, str]]) -> str:
    target = doc["target"]
    src = doc["source"]
    vnote = BUNDLE_VERIFICATION_NOTE[target]
    actions = ", ".join(op["action"] for op in doc["operations"])
    if target == "solidworks":
        files_block = (
            "- plan.txt             dry-run 操作计划（步骤 / api_calls / 脚本草案）\n"
            "- solidworks_macro.bas  VBA 宏草案（.bas，每个操作一个 Sub；需真机逐项核对）\n"
            "- solidworks_com.py     Python COM 草案（pywin32，Windows only；需真机逐项核对）\n"
            "- README_BRIDGE.txt     本说明"
        )
        extra = (
            "需 Windows + 本机 SolidWorks 授权 + pywin32；VBA 宏需导入 SolidWorks 宏编辑器，\n"
            "   Python 草案需在已装 pywin32 的 Windows Python 中运行；COM 调用签名（LoadFile4 /\n"
            "   OpenDoc6 / SaveAs3）、返回值、单位与授权行为均未在真机验证，请先在测试副本上核对。"
        )
    else:
        files_block = (
            "- plan.txt             dry-run 操作计划（步骤 / commands / .scr 脚本草案）\n"
            "- autocad_batch.scr    纯 ASCII 的 AutoCAD 命令脚本草案（每个操作一段；需真机逐行核对）\n"
            "- README_BRIDGE.txt     本说明"
        )
        extra = (
            "需 Windows + 本机 AutoCAD；.scr 可用 SCRIPT 命令加载，但 -PLOT 提示序列随 AutoCAD\n"
            "   版本略有差异，本草案未在真机验证，请先逐行核对打印机名/纸张名/打印样式表；\n"
            "   AutoCAD 原生不支持 STEP 导入，AutoCAD 目标请使用 DXF/DWG 图纸源。"
        )
    steps = [
        "脚本中的 <SOURCE_PATH> / <OUTPUT_PATH> 占位符需替换为真机上的绝对路径；\n"
        "   为避免泄露本机路径，脚本包不写入任何本机绝对路径。",
        extra,
        "本仓库不会自动执行这些脚本；执行默认关闭（POST /api/v2/bridge/execute 默认 403 BRIDGE_DISABLED）。",
        "包内不含任何配对令牌、API Key 或本机绝对路径；详见 plan.txt 的 blocked_reasons / honesty_note。",
    ]
    numbered = "\n".join(f"{i}. {s}" for i, s in enumerate(steps, start=1))
    text = (
        "AI Design Studio — CAD Bridge dry-run 脚本包\n"
        "=======================================================\n"
        f"目标软件 target : {target}\n"
        f"操作 actions    : {actions}\n"
        f"状态            : {vnote}\n"
        "executed=false · dry_run=true · requires_real_machine_verification=true\n"
        f"源文件（仅文件名 / 大小 / SHA-256，不含绝对路径）: {src.get('filename', '')} · "
        f"{src.get('size_bytes', 0)} bytes · sha256 {src.get('sha256', '')}\n"
        f"源文件签名检查: {src.get('signature_checked')} · geometry_verified=false（未解析几何）\n"
        "\n"
        "重要说明\n"
        "--------\n"
        "本脚本包由 POST /api/v2/bridge/export-bundle 在未连接本机 CAD 的环境中生成；\n"
        "没有启动、驱动或验证过 SolidWorks / AutoCAD。\n"
        "\n"
        "包内文件\n"
        "--------\n"
        f"{files_block}\n"
        "\n"
        "使用前必须知道\n"
        "--------------\n"
        f"{numbered}\n"
    )
    return _sanitize_bundle_text(text, replacements)


def _build_bundle_files(doc: dict[str, Any]) -> list[tuple[str, str]]:
    target = doc["target"]
    replacements = _bundle_replacements(doc)
    src_path = str(doc["source"]["path"])
    out_paths = [op["output_path"] for op in doc["operations"] if isinstance(op.get("output_path"), str)]
    files: list[tuple[str, str]] = [("plan.txt", _bundle_plan_text(doc, replacements))]
    if target == "solidworks":
        files.append(("solidworks_macro.bas", _solidworks_vba_bundle(doc, replacements)))
        files.append(("solidworks_com.py", _solidworks_python_bundle(doc, replacements)))
    else:
        files.append(("autocad_batch.scr", _autocad_scr_bundle(doc, replacements)))
    files.append(("README_BRIDGE.txt", _bundle_readme(doc, replacements)))
    # 防泄露自检（fail-closed）：任何条目不得残留源/输出本机绝对路径
    for name, text in files:
        for raw in [src_path, *out_paths]:
            for variant in _path_replace_variants(raw):
                if variant and variant in text:
                    raise BridgeProtocolError(
                        "COMMAND_REJECTED",
                        f"bundle file {name} still contains a local absolute path; refusing to export",
                        field="source_path",
                    )
    expected = BUNDLE_ENTRIES_BY_TARGET[target]
    if tuple(n for n, _ in files) != expected:  # pragma: no cover - defensive
        raise BridgeProtocolError("INVALID_REQUEST", "bundle entry list mismatch")
    return files


def _build_bundle_zip(files: list[tuple[str, str]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for name, text in files:
            data = text.encode("ascii" if name.endswith(".scr") else "utf-8")
            info = zipfile.ZipInfo(filename=name, date_time=_ZIP_FIXED_DATETIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            zf.writestr(info, data)
    return buf.getvalue()


def _bundle_filename(doc: dict[str, Any]) -> str:
    target = doc["target"]
    stem = _OUTPUT_NAME_SAFE_RE.sub("_", Path(doc["source"]["filename"]).stem)[:48] or "source"
    actions = "-".join(op["action"] for op in doc["operations"])[:48]
    return f"bridge_bundle_{target}_{stem}_{actions}.zip".replace(" ", "_")


def build_bridge_router() -> APIRouter:
    api = APIRouter(prefix="/api/v2/bridge", tags=["phase4-cad-bridge"])

    @api.get("/status")
    def bridge_status(request: Request) -> JSONResponse:
        report = _get_probe_report(request)
        targets = report.get("targets", {})
        sw = targets.get("solidworks") or probe_capability("solidworks").to_dict()
        acad = targets.get("autocad") or probe_capability("autocad").to_dict()
        body = {
            "ok": True,
            "module": MODULE_NAME,
            "executed": False,
            "dry_run": True,
            "platform": report.get("platform", {}),
            "targets": {"solidworks": sw, "autocad": acad},
            "any_target_available": bool(sw.get("available") or acad.get("available")),
            "probe_mode": report.get("probe_mode", "read_only_no_cad_launch"),
            "agent_enabled": False,
            "agent": {
                "enabled": False,
                "auto_start": False,
                "listens_on_network": False,
                "bind_host": LOOPBACK_HOST,
                "token_required": True,
                "script_execution_default": "disabled",
                "routes": AGENT_ROUTES,
            },
            "execution_enabled": bool(getattr(request.app.state, "bridge_execution_enabled", False)),
            "requires_real_machine_verification": True,
            "honesty_note": HONESTY_NOTE,
        }
        return JSONResponse(status_code=200, content=body)

    @api.post("/plan")
    def bridge_plan(payload: BridgePlanIn, request: Request, download: bool = False) -> Response:
        doc, err = _build_plan_doc(request, payload)
        if err is not None:
            return err
        assert doc is not None
        fname = doc["download"]["filename"]
        if download:
            return Response(
                content=doc["plan_text"].encode("utf-8"),
                media_type="text/plain; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="{fname}"',
                    "X-Content-Type-Options": "nosniff",
                },
            )
        return JSONResponse(status_code=200, content=doc)

    @api.post("/export-bundle")
    def bridge_export_bundle(payload: BridgePlanIn, request: Request) -> Response:
        """一键导出 dry-run 脚本包（内存流式 .zip）：只打包草案文本与脚本，零执行、零泄露。"""
        doc, err = _build_plan_doc(request, payload)
        if err is not None:
            return err
        assert doc is not None
        try:
            files = _build_bundle_files(doc)
        except BridgeProtocolError as exc:
            return _protocol_error(exc)
        zip_bytes = _build_bundle_zip(files)
        fname = _bundle_filename(doc)
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{fname}"',
                "Content-Length": str(len(zip_bytes)),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
                "X-Bridge-Dry-Run": "true",
                "X-Bridge-Executed": "false",
                "X-Bridge-Requires-Real-Machine-Verification": "true",
                "X-Bridge-Bundle-Entries": ",".join(n for n, _ in files),
            },
        )

    @api.post("/execute")
    def bridge_execute(payload: BridgeExecuteIn, request: Request) -> JSONResponse:
        if payload.target not in CAD_TARGETS:
            return _error(422, "INVALID_TARGET", f"target must be one of {list(CAD_TARGETS)}, got {payload.target!r}")
        if payload.action not in BRIDGE_ACTIONS:
            return _error(422, "INVALID_ACTION", f"action must be one of {list(BRIDGE_ACTIONS)}, got {payload.action!r}")

        report = _get_probe_report(request)
        capability = _capability_from_report(report, payload.target)
        cap_reasons = list(capability.get("reasons") or [])
        enabled = bool(getattr(request.app.state, "bridge_execution_enabled", False))

        if not enabled:
            return _error(
                403,
                "BRIDGE_DISABLED",
                "Phase 4 桥接执行默认关闭（execution_enabled=false）：不会驱动任何本机 CAD；"
                "请使用 POST /api/v2/bridge/plan 生成 dry-run 计划。",
                reasons=["bridge_execution_disabled"],
                requested={"target": payload.target, "action": payload.action},
                capability_available=bool(capability.get("available")),
                capability_reasons=cap_reasons,
                honesty_note="未执行任何 CAD 操作（零假成功）。",
            )

        if payload.action == "batch_script":
            return _error(
                403,
                "SCRIPT_EXECUTION_DISABLED",
                "任意脚本批处理（batch_script）默认禁用且本阶段未实现真实执行；仅允许 dry-run 计划。",
                reasons=["batch_script_disabled"],
                requested={"target": payload.target, "action": payload.action},
                honesty_note="未执行任何脚本（零假成功）。",
            )

        # 即使执行开关被显式打开，也走真实探测 + fail-closed 适配器（本机不可用 → 503）。
        if not capability.get("available"):
            return _error(
                503,
                "BRIDGE_UNAVAILABLE",
                f"本机没有可用的 {payload.target} COM 环境；不会假装已驱动 CAD。",
                reasons=cap_reasons or ["bridge_unavailable"],
                requested={"target": payload.target, "action": payload.action},
                capability=capability,
                honesty_note="未执行任何 CAD 操作（fail-closed）。",
            )

        req_data: dict[str, Any] = {
            "target": payload.target,
            "action": payload.action,
            "source_path": payload.source_path,
            "output_path": payload.output_path,
            "parameters": payload.parameters,
            "dry_run": False,
        }
        if payload.job_id is not None:
            req_data["job_id"] = payload.job_id
        try:
            req = BridgeJobRequest.from_dict(req_data)
        except BridgeProtocolError as exc:
            return _protocol_error(exc)

        adapter = SolidWorksBridge() if payload.target == "solidworks" else AutoCADBridge()
        result = adapter.execute(req, allow_execute=True)
        d = result.to_dict()
        if result.status == "ok":
            return JSONResponse(status_code=200, content=d)
        if result.status == "unavailable":
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "executed": False,
                    "dry_run": d["dry_run"],
                    "error": {
                        "code": "BRIDGE_UNAVAILABLE",
                        "message": result.error_message or "bridge unavailable",
                        "reasons": result.reasons,
                        "adapter_error_code": result.error_code,
                        "details": result.details,
                    },
                    "result": d,
                },
            )
        return JSONResponse(
            status_code=502,
            content={
                "ok": False,
                "executed": False,
                "dry_run": False,
                "error": {
                    "code": "COM_ERROR",
                    "message": result.error_message or "COM error",
                    "reasons": result.reasons,
                    "details": result.details,
                },
                "result": d,
            },
        )

    return api


__all__ = [
    "ALLOWED_SOURCE_EXT",
    "BUNDLE_ENTRIES_BY_TARGET",
    "BridgeExecuteIn",
    "BridgePlanIn",
    "HONESTY_NOTE",
    "MODULE_NAME",
    "PLAN_ACTIONS_BY_TARGET",
    "build_bridge_router",
]
