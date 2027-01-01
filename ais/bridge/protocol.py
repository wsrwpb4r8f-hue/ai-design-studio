"""Phase 4 第一棒：SolidWorks / AutoCAD Local Agent 桥接协议（跨平台、纯数据结构）。

本模块只定义协议数据结构、统一错误码、序列化 schema 与 JSON 校验；
**不导入 pywin32、不启动任何 CAD、不联网、不执行任何本机命令**。

设计口径（与 ``docs/ARCHITECTURE.md`` §9 一致）：
  * 命令是**类型化**的（``BridgeJobRequest`` 限定 target / action / 路径 / 扁平参数），
    不是任意脚本字符串；
  * 未执行时 ``executed=False``；只有真实成功才允许 ``executed=True``；
  * ``status="unavailable"`` 必须带 ``reasons[]`` 与 ``error_code``（诚实、fail-closed）；
  * dry-run 计划状态为 ``status="planned"``，永远 ``executed=False``。
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal, get_args

from ais.spec.schema import lightweight_validate

PROTOCOL_VERSION = "bridge.v1"

CadTarget = Literal["solidworks", "autocad"]
BridgeAction = Literal["probe", "import_step", "open_drawing", "export_pdf", "batch_script"]

CAD_TARGETS: tuple[str, ...] = get_args(CadTarget)
BRIDGE_ACTIONS: tuple[str, ...] = get_args(BridgeAction)

PROG_IDS: dict[str, str] = {
    "solidworks": "SldWorks.Application",
    "autocad": "AutoCAD.Application",
}

RESULT_STATUSES: tuple[str, ...] = ("ok", "planned", "unavailable", "rejected", "error")

# ---------------------------------------------------------------------------
# 统一原因码（reasons[]，小写 snake_case）与错误码（ERROR_CODES，大写）
# ---------------------------------------------------------------------------
REASON_PLATFORM_NOT_WINDOWS = "platform_not_windows"
REASON_PYWIN32_MISSING = "pywin32_missing"
REASON_SOLIDWORKS_NOT_INSTALLED = "solidworks_not_installed"
REASON_AUTOCAD_NOT_INSTALLED = "autocad_not_installed"
REASON_EXECUTION_NOT_AUTHORIZED = "execution_not_authorized"
REASON_BRIDGE_EXECUTION_DISABLED = "bridge_execution_disabled"
REASON_AGENT_DISABLED = "agent_disabled"
REASON_BATCH_SCRIPT_DISABLED = "batch_script_disabled"
REASON_ACTION_NOT_SUPPORTED = "action_not_supported_on_target"
REASON_COM_ERROR = "com_error"
REASON_PATH_TRAVERSAL = "path_traversal_detected"
REASON_PATH_NOT_ALLOWED = "path_not_allowed"
REASON_TOKEN_MISSING = "token_required"
REASON_TOKEN_INVALID = "invalid_token"
REASON_BIND_NOT_LOOPBACK = "bind_address_not_loopback"

REASONS: tuple[str, ...] = (
    REASON_PLATFORM_NOT_WINDOWS,
    REASON_PYWIN32_MISSING,
    REASON_SOLIDWORKS_NOT_INSTALLED,
    REASON_AUTOCAD_NOT_INSTALLED,
    REASON_EXECUTION_NOT_AUTHORIZED,
    REASON_BRIDGE_EXECUTION_DISABLED,
    REASON_AGENT_DISABLED,
    REASON_BATCH_SCRIPT_DISABLED,
    REASON_ACTION_NOT_SUPPORTED,
    REASON_COM_ERROR,
    REASON_PATH_TRAVERSAL,
    REASON_PATH_NOT_ALLOWED,
    REASON_TOKEN_MISSING,
    REASON_TOKEN_INVALID,
    REASON_BIND_NOT_LOOPBACK,
)

# 每个错误码对应的 HTTP 状态码与中文说明（API 层直接引用，避免各处硬编码）。
ERROR_CODES: dict[str, dict[str, Any]] = {
    "BRIDGE_DISABLED": {
        "http_status": 403,
        "description": "桥接执行默认关闭（Phase 4：默认不驱动任何本机 CAD，仅 dry-run 计划）。",
    },
    "BRIDGE_UNAVAILABLE": {
        "http_status": 503,
        "description": "本机没有可用的 SolidWorks / AutoCAD COM 环境（非 Windows / 缺 pywin32 / 未安装）。",
    },
    "SCRIPT_EXECUTION_DISABLED": {
        "http_status": 403,
        "description": "任意脚本批处理（batch_script）默认禁用，仅允许 dry-run 草案审阅。",
    },
    "PLATFORM_NOT_WINDOWS": {
        "http_status": 503,
        "description": "当前系统不是 Windows，无法通过 COM 驱动 SolidWorks / AutoCAD。",
    },
    "PYWIN32_MISSING": {
        "http_status": 503,
        "description": "缺少 pywin32（win32com.client），无法调用 COM。",
    },
    "SOLIDWORKS_NOT_INSTALLED": {
        "http_status": 503,
        "description": "未检测到 SolidWorks（注册表 ProgID / 进程均未确认）。",
    },
    "AUTOCAD_NOT_INSTALLED": {
        "http_status": 503,
        "description": "未检测到 AutoCAD（注册表 ProgID / 进程均未确认）。",
    },
    "UNSUPPORTED_ACTION_FOR_TARGET": {
        "http_status": 422,
        "description": "该 action 不适用于所选 CAD 目标（例如 AutoCAD 原生不支持 STEP 导入）。",
    },
    "INVALID_TARGET": {"http_status": 422, "description": "target 必须是 solidworks 或 autocad。"},
    "INVALID_ACTION": {"http_status": 422, "description": "action 不在 BridgeAction 白名单内。"},
    "INVALID_REQUEST": {"http_status": 422, "description": "请求体结构/字段组合非法。"},
    "INVALID_PATH": {"http_status": 422, "description": "路径为空、过长、含控制字符或不是绝对路径。"},
    "PATH_TRAVERSAL_DETECTED": {"http_status": 422, "description": "路径包含 '..' 穿越片段，已拒绝。"},
    "PATH_NOT_ALLOWED": {"http_status": 403, "description": "路径不在允许的目录白名单内（或经符号链接逃逸）。"},
    "INVALID_PARAMETER": {"http_status": 422, "description": "parameters 不是合法的扁平标量键值对象。"},
    "COMMAND_REJECTED": {
        "http_status": 422,
        "description": "命令参数未通过白名单/注入字符校验（类型化命令红线）。",
    },
    "INVALID_TOKEN": {"http_status": 401, "description": "配对 token 不正确。"},
    "TOKEN_REQUIRED": {"http_status": 401, "description": "缺少配对 token。"},
    "BIND_ADDRESS_NOT_ALLOWED": {
        "http_status": 403,
        "description": "Local Agent 只允许绑定 127.0.0.1，拒绝其他地址。",
    },
    "INVALID_FILE_TYPE": {"http_status": 422, "description": "文件扩展名不符合该 action / target 的要求。"},
    "FILE_NOT_FOUND": {"http_status": 404, "description": "源文件不存在。"},
    "INVALID_SOURCE_FILE": {"http_status": 422, "description": "源文件内容签名校验失败（不是有效 STEP / DXF / DWG）。"},
    "UNSUPPORTED_SOURCE_FOR_TARGET": {
        "http_status": 422,
        "description": "源文件类型无法用于所选目标（例如 AutoCAD 不能原生打开 STEP）。",
    },
    "COM_ERROR": {"http_status": 502, "description": "COM 调用抛出异常（无假成功）。"},
}

ERROR_CODE_NAMES: tuple[str, ...] = tuple(ERROR_CODES)


class BridgeProtocolError(ValueError):
    """协议级错误：带统一错误码（见 ``ERROR_CODES``）。"""

    def __init__(self, code: str, message: str, *, field: str | None = None, **extra: Any) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown bridge error code {code!r}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field
        self.extra = dict(extra)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.field is not None:
            out["field"] = self.field
        out.update(self.extra)
        return out


def error_http_status(code: str) -> int:
    if code not in ERROR_CODES:
        return 500
    return int(ERROR_CODES[code]["http_status"])


def reason_to_error_code(reason: str) -> str:
    """把原因码映射到统一错误码（未知原因按 BRIDGE_UNAVAILABLE 处理）。"""
    return {
        REASON_PLATFORM_NOT_WINDOWS: "PLATFORM_NOT_WINDOWS",
        REASON_PYWIN32_MISSING: "PYWIN32_MISSING",
        REASON_SOLIDWORKS_NOT_INSTALLED: "SOLIDWORKS_NOT_INSTALLED",
        REASON_AUTOCAD_NOT_INSTALLED: "AUTOCAD_NOT_INSTALLED",
        REASON_EXECUTION_NOT_AUTHORIZED: "BRIDGE_DISABLED",
        REASON_BRIDGE_EXECUTION_DISABLED: "BRIDGE_DISABLED",
        REASON_AGENT_DISABLED: "BRIDGE_DISABLED",
        REASON_BATCH_SCRIPT_DISABLED: "SCRIPT_EXECUTION_DISABLED",
        REASON_ACTION_NOT_SUPPORTED: "UNSUPPORTED_ACTION_FOR_TARGET",
        REASON_COM_ERROR: "COM_ERROR",
        REASON_PATH_TRAVERSAL: "PATH_TRAVERSAL_DETECTED",
        REASON_PATH_NOT_ALLOWED: "PATH_NOT_ALLOWED",
        REASON_TOKEN_MISSING: "TOKEN_REQUIRED",
        REASON_TOKEN_INVALID: "INVALID_TOKEN",
        REASON_BIND_NOT_LOOPBACK: "BIND_ADDRESS_NOT_ALLOWED",
    }.get(reason, "BRIDGE_UNAVAILABLE")


# ---------------------------------------------------------------------------
# 路径 / 参数校验（注入防护）
# ---------------------------------------------------------------------------
MAX_PATH_LEN = 1024
MAX_PARAMETERS = 32
MAX_PARAM_STR_LEN = 256

_PATH_FORBIDDEN_CHARS = ("\x00", "\n", "\r")
_WINDOWS_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_PARAM_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
# 类型化命令参数里不允许 shell / 脚本 / 控制字符：
# 参数只能来自白名单键，且值只能是标量，不能携带命令分隔符、管道、重定向、变量展开。
_PARAM_INJECTION_RE = re.compile(r"[\x00-\x1f\x7f;|&`$<>(){}]")
_SCRIPT_UNSAFE_PATH_RE = re.compile(r'[";\x00-\x1f\x7f]')


def validate_path_text(value: Any, *, field_name: str = "path") -> str:
    """基础路径文本校验：非空、绝对路径、无控制字符、拒绝任何 '..' 片段。

    注意：这里只做协议层文本校验；是否落在允许目录白名单由调用方（例如
    ``ais.bridge.agent_server.validate_allowed_path``）再校验。
    """
    if not isinstance(value, str) or not value.strip():
        raise BridgeProtocolError("INVALID_PATH", f"{field_name} must be a non-empty string", field=field_name)
    if len(value) > MAX_PATH_LEN:
        raise BridgeProtocolError("INVALID_PATH", f"{field_name} longer than {MAX_PATH_LEN} characters", field=field_name)
    if any(ch in value for ch in _PATH_FORBIDDEN_CHARS):
        raise BridgeProtocolError(
            "PATH_TRAVERSAL_DETECTED",
            f"{field_name} contains NUL/CR/LF control characters",
            field=field_name,
        )
    parts = re.split(r"[\\/]+", value)
    if ".." in parts:
        raise BridgeProtocolError(
            "PATH_TRAVERSAL_DETECTED",
            f"{field_name} contains '..' traversal segment",
            field=field_name,
        )
    is_abs = value.startswith("/") or bool(_WINDOWS_ABS_RE.match(value)) or value.startswith("\\\\")
    if not is_abs:
        raise BridgeProtocolError("INVALID_PATH", f"{field_name} must be an absolute path", field=field_name)
    return value


def validate_script_safe_path(value: Any, *, field_name: str = "path") -> str:
    """校验将要嵌入 VBA / .scr 脚本文本的路径：不允许引号、分号、控制字符。"""
    text = validate_path_text(value, field_name=field_name)
    if _SCRIPT_UNSAFE_PATH_RE.search(text):
        raise BridgeProtocolError(
            "COMMAND_REJECTED",
            f"{field_name} contains characters that are unsafe to embed in a script (\" ; or control chars)",
            field=field_name,
        )
    return text


def validate_parameters(
    parameters: Any,
    *,
    allowed_keys: set[str] | frozenset[str] | None = None,
    field_name: str = "parameters",
) -> dict[str, Any]:
    """校验类型化命令参数：只允许扁平的 bool / int / float / 短字符串 标量。

    * 键名必须匹配 ``^[a-z][a-z0-9_]{0,47}$``；
    * 如给出 ``allowed_keys``，未知键一律 ``COMMAND_REJECTED``；
    * 字符串里出现控制字符或 shell/脚本元字符（``; | & ` $ < > ( ) { }``）一律拒绝；
    * 不允许嵌套 dict / list / None（防止夹带脚本或任意结构）。
    """
    if parameters is None:
        return {}
    if not isinstance(parameters, dict):
        raise BridgeProtocolError("INVALID_PARAMETER", f"{field_name} must be an object", field=field_name)
    if len(parameters) > MAX_PARAMETERS:
        raise BridgeProtocolError(
            "INVALID_PARAMETER", f"{field_name} has more than {MAX_PARAMETERS} keys", field=field_name
        )
    out: dict[str, Any] = {}
    for key, val in parameters.items():
        if not isinstance(key, str) or not _PARAM_KEY_RE.match(key):
            raise BridgeProtocolError(
                "COMMAND_REJECTED",
                f"{field_name} key {key!r} must match ^[a-z][a-z0-9_]{{0,47}}$",
                field=field_name,
            )
        if allowed_keys is not None and key not in allowed_keys:
            raise BridgeProtocolError(
                "COMMAND_REJECTED",
                f"{field_name}.{key} is not in the allowed parameter whitelist {sorted(allowed_keys)}",
                field=field_name,
            )
        if isinstance(val, bool):
            out[key] = val
        elif isinstance(val, int):
            if abs(val) > 10**9:
                raise BridgeProtocolError("INVALID_PARAMETER", f"{field_name}.{key} integer out of range", field=field_name)
            out[key] = val
        elif isinstance(val, float):
            if val != val or val in (float("inf"), float("-inf")) or abs(val) > 1e9:
                raise BridgeProtocolError("INVALID_PARAMETER", f"{field_name}.{key} float is not finite/in range", field=field_name)
            out[key] = val
        elif isinstance(val, str):
            if len(val) > MAX_PARAM_STR_LEN:
                raise BridgeProtocolError(
                    "INVALID_PARAMETER", f"{field_name}.{key} string longer than {MAX_PARAM_STR_LEN}", field=field_name
                )
            if _PARAM_INJECTION_RE.search(val):
                raise BridgeProtocolError(
                    "COMMAND_REJECTED",
                    f"{field_name}.{key} contains forbidden shell/script/control characters",
                    field=field_name,
                )
            out[key] = val
        else:
            raise BridgeProtocolError(
                "INVALID_PARAMETER",
                f"{field_name}.{key} must be a flat scalar (bool/int/float/str), got {type(val).__name__}",
                field=field_name,
            )
    return out


# ---------------------------------------------------------------------------
# JSON Schema（Draft 2020-12 风格；复用 ais.spec.schema.lightweight_validate）
# ---------------------------------------------------------------------------
BRIDGE_CAPABILITY_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "BridgeCapability",
    "type": "object",
    "additionalProperties": False,
    "required": ["target", "available", "platform", "is_windows", "prog_id", "reasons", "requires_real_machine_verification"],
    "properties": {
        "target": {"enum": list(CAD_TARGETS)},
        "available": {"type": "boolean"},
        "platform": {"type": "string", "maxLength": 64},
        "is_windows": {"type": "boolean"},
        "prog_id": {"type": "string", "maxLength": 64},
        "pywin32_available": {"type": "boolean"},
        "comtypes_available": {"type": "boolean"},
        "registry_progid_found": {"oneOf": [{"type": "boolean"}, {"type": "null"}]},
        "process_running": {"oneOf": [{"type": "boolean"}, {"type": "null"}]},
        "installed": {"type": "boolean"},
        "version": {"oneOf": [{"type": "string", "maxLength": 64}, {"type": "null"}]},
        "reasons": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 64}},
        "checks": {"type": "object"},
        "requires_real_machine_verification": {"type": "boolean"},
        "honesty_note": {"type": "string", "maxLength": 2000},
    },
}

BRIDGE_JOB_REQUEST_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "BridgeJobRequest",
    "type": "object",
    "additionalProperties": False,
    "required": ["target", "action"],
    "properties": {
        "job_id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_\\-]{0,63}$"},
        "target": {"enum": list(CAD_TARGETS)},
        "action": {"enum": list(BRIDGE_ACTIONS)},
        "source_path": {"oneOf": [{"type": "string", "maxLength": MAX_PATH_LEN}, {"type": "null"}]},
        "output_path": {"oneOf": [{"type": "string", "maxLength": MAX_PATH_LEN}, {"type": "null"}]},
        "parameters": {"type": "object"},
        "dry_run": {"type": "boolean"},
        "requested_by": {"oneOf": [{"type": "string", "maxLength": 120}, {"type": "null"}]},
    },
}

BRIDGE_JOB_RESULT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "BridgeJobResult",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "schema_version",
        "job_id",
        "target",
        "action",
        "status",
        "executed",
        "dry_run",
        "reasons",
        "details",
        "requires_real_machine_verification",
    ],
    "properties": {
        "schema_version": {"const": PROTOCOL_VERSION},
        "job_id": {"type": "string", "minLength": 1, "maxLength": 64},
        "target": {"enum": list(CAD_TARGETS)},
        "action": {"enum": list(BRIDGE_ACTIONS)},
        "status": {"enum": list(RESULT_STATUSES)},
        "executed": {"type": "boolean"},
        "dry_run": {"type": "boolean"},
        "error_code": {"oneOf": [{"enum": list(ERROR_CODE_NAMES)}, {"type": "null"}]},
        "error_message": {"oneOf": [{"type": "string", "maxLength": 2000}, {"type": "null"}]},
        "reasons": {"type": "array", "items": {"type": "string", "minLength": 1, "maxLength": 64}},
        "details": {"type": "object"},
        "honesty_note": {"type": "string", "maxLength": 2000},
        "requires_real_machine_verification": {"type": "boolean"},
    },
}

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,63}$")


def new_job_id() -> str:
    return f"brg_{uuid.uuid4().hex[:12]}"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------
@dataclass
class BridgeCapability:
    """一次本机环境探测的诚实结论（不可用必须带 reasons[]）。"""

    target: str
    available: bool = False
    platform: str = ""
    is_windows: bool = False
    prog_id: str = ""
    pywin32_available: bool = False
    comtypes_available: bool = False
    registry_progid_found: bool | None = None
    process_running: bool | None = None
    installed: bool = False
    version: str | None = None
    reasons: list[str] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)
    requires_real_machine_verification: bool = True
    honesty_note: str = ""

    def __post_init__(self) -> None:
        if not self.prog_id and self.target in PROG_IDS:
            self.prog_id = PROG_IDS[self.target]

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "available": bool(self.available),
            "platform": self.platform,
            "is_windows": bool(self.is_windows),
            "prog_id": self.prog_id,
            "pywin32_available": bool(self.pywin32_available),
            "comtypes_available": bool(self.comtypes_available),
            "registry_progid_found": self.registry_progid_found,
            "process_running": self.process_running,
            "installed": bool(self.installed),
            "version": self.version,
            "reasons": list(self.reasons),
            "checks": dict(self.checks),
            "requires_real_machine_verification": bool(self.requires_real_machine_verification),
            "honesty_note": self.honesty_note,
        }

    def validate(self) -> list[str]:
        errs = lightweight_validate(self.to_dict(), BRIDGE_CAPABILITY_SCHEMA, BRIDGE_CAPABILITY_SCHEMA, "$")
        if errs:
            return errs
        if self.available and not self.is_windows:
            errs.append("$.available: non-Windows machine cannot be available")
        if self.available and self.reasons:
            errs.append("$.reasons: available capability must not carry blocking reasons")
        if not self.available and not self.reasons:
            errs.append("$.reasons: unavailable capability must explain why (reasons[] non-empty)")
        if self.target in PROG_IDS and self.prog_id != PROG_IDS[self.target]:
            errs.append(f"$.prog_id: expected {PROG_IDS[self.target]!r} for {self.target!r}")
        return errs

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BridgeCapability:
        errs = lightweight_validate(data, BRIDGE_CAPABILITY_SCHEMA, BRIDGE_CAPABILITY_SCHEMA, "$")
        if errs:
            raise BridgeProtocolError("INVALID_REQUEST", "; ".join(errs))
        cap = cls(**{k: data[k] for k in data})
        cap_errs = cap.validate()
        if cap_errs:
            raise BridgeProtocolError("INVALID_REQUEST", "; ".join(cap_errs))
        return cap


@dataclass
class BridgeJobRequest:
    """类型化桥接任务请求（白名单 action + 路径 + 扁平参数）。"""

    target: str
    action: str
    job_id: str = field(default_factory=new_job_id)
    source_path: str | None = None
    output_path: str | None = None
    parameters: dict[str, Any] = field(default_factory=dict)
    dry_run: bool = True
    requested_by: str | None = None

    def __post_init__(self) -> None:
        if self.target not in CAD_TARGETS:
            raise BridgeProtocolError("INVALID_TARGET", f"target must be one of {list(CAD_TARGETS)}, got {self.target!r}", field="target")
        if self.action not in BRIDGE_ACTIONS:
            raise BridgeProtocolError("INVALID_ACTION", f"action must be one of {list(BRIDGE_ACTIONS)}, got {self.action!r}", field="action")
        if not isinstance(self.job_id, str) or not _JOB_ID_RE.match(self.job_id):
            raise BridgeProtocolError("INVALID_REQUEST", f"job_id {self.job_id!r} is not valid", field="job_id")
        if not isinstance(self.dry_run, bool):
            raise BridgeProtocolError("INVALID_REQUEST", "dry_run must be a boolean", field="dry_run")
        if self.source_path is not None:
            self.source_path = validate_path_text(self.source_path, field_name="source_path")
        if self.output_path is not None:
            self.output_path = validate_path_text(self.output_path, field_name="output_path")
        self.parameters = validate_parameters(self.parameters)
        if self.requested_by is not None and (not isinstance(self.requested_by, str) or len(self.requested_by) > 120):
            raise BridgeProtocolError("INVALID_REQUEST", "requested_by must be a string <= 120 chars", field="requested_by")
        self._validate_semantics()

    def _validate_semantics(self) -> None:
        if self.action == "probe":
            return
        if self.action == "batch_script":
            # 脚本草案可以只带 parameters；执行时由适配器再 fail-closed。
            return
        if self.action in ("import_step", "open_drawing", "export_pdf") and not self.source_path:
            raise BridgeProtocolError(
                "INVALID_REQUEST", f"action {self.action!r} requires source_path", field="source_path"
            )
        if self.action == "export_pdf" and not self.output_path:
            raise BridgeProtocolError("INVALID_REQUEST", "action 'export_pdf' requires output_path", field="output_path")

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "target": self.target,
            "action": self.action,
            "source_path": self.source_path,
            "output_path": self.output_path,
            "parameters": dict(self.parameters),
            "dry_run": bool(self.dry_run),
            "requested_by": self.requested_by,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_dict(cls, data: Any) -> BridgeJobRequest:
        if not isinstance(data, dict):
            raise BridgeProtocolError("INVALID_REQUEST", "request must be a JSON object")
        if "target" in data and data["target"] not in CAD_TARGETS:
            raise BridgeProtocolError("INVALID_TARGET", f"target must be one of {list(CAD_TARGETS)}, got {data['target']!r}", field="target")
        if "action" in data and data["action"] not in BRIDGE_ACTIONS:
            raise BridgeProtocolError("INVALID_ACTION", f"action must be one of {list(BRIDGE_ACTIONS)}, got {data['action']!r}", field="action")
        errs = lightweight_validate(data, BRIDGE_JOB_REQUEST_SCHEMA, BRIDGE_JOB_REQUEST_SCHEMA, "$")
        if errs:
            raise BridgeProtocolError("INVALID_REQUEST", "; ".join(errs))
        return cls(**{k: data[k] for k in data})

    @classmethod
    def from_json(cls, text: str) -> BridgeJobRequest:
        try:
            data = json.loads(text)
        except Exception as exc:
            raise BridgeProtocolError("INVALID_REQUEST", f"invalid JSON: {exc}") from None
        return cls.from_dict(data)


@dataclass
class BridgeJobResult:
    """统一结果信封（OpResult 风格）：诚实标注 status / executed / reasons[]。"""

    job_id: str
    target: str
    action: str
    status: str
    executed: bool = False
    dry_run: bool = True
    error_code: str | None = None
    error_message: str | None = None
    reasons: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    honesty_note: str = ""
    requires_real_machine_verification: bool = True

    def __post_init__(self) -> None:
        if self.target not in CAD_TARGETS:
            raise BridgeProtocolError("INVALID_TARGET", f"invalid target {self.target!r}")
        if self.action not in BRIDGE_ACTIONS:
            raise BridgeProtocolError("INVALID_ACTION", f"invalid action {self.action!r}")
        if self.status not in RESULT_STATUSES:
            raise BridgeProtocolError("INVALID_REQUEST", f"invalid result status {self.status!r}")
        if self.error_code is not None and self.error_code not in ERROR_CODES:
            raise BridgeProtocolError("INVALID_REQUEST", f"unknown error_code {self.error_code!r}")

    def validate(self) -> list[str]:
        d = self.to_dict()
        errs = lightweight_validate(d, BRIDGE_JOB_RESULT_SCHEMA, BRIDGE_JOB_RESULT_SCHEMA, "$")
        if errs:
            return errs
        if self.executed and self.status != "ok":
            errs.append("$.executed: only status='ok' may set executed=True")
        if self.dry_run and self.executed:
            errs.append("$.executed: dry_run results must never claim executed=True")
        if self.status == "ok" and self.error_code is not None:
            errs.append("$.error_code: status='ok' must not carry an error_code")
        if self.status in ("unavailable", "rejected", "error"):
            if not self.error_code:
                errs.append(f"$.error_code: status={self.status!r} requires an error_code")
            if not self.reasons:
                errs.append(f"$.reasons: status={self.status!r} requires non-empty reasons[]")
        if self.status == "unavailable" and self.executed:
            errs.append("$.executed: unavailable results must have executed=False")
        return errs

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": PROTOCOL_VERSION,
            "job_id": self.job_id,
            "target": self.target,
            "action": self.action,
            "status": self.status,
            "executed": bool(self.executed),
            "dry_run": bool(self.dry_run),
            "error_code": self.error_code,
            "error_message": self.error_message,
            "reasons": list(self.reasons),
            "details": dict(self.details),
            "honesty_note": self.honesty_note,
            "requires_real_machine_verification": bool(self.requires_real_machine_verification),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_dict(cls, data: Any) -> BridgeJobResult:
        if not isinstance(data, dict):
            raise BridgeProtocolError("INVALID_REQUEST", "result must be a JSON object")
        errs = lightweight_validate(data, BRIDGE_JOB_RESULT_SCHEMA, BRIDGE_JOB_RESULT_SCHEMA, "$")
        if errs:
            raise BridgeProtocolError("INVALID_REQUEST", "; ".join(errs))
        kwargs = {k: data[k] for k in data if k != "schema_version"}
        res = cls(**kwargs)
        res_errs = res.validate()
        if res_errs:
            raise BridgeProtocolError("INVALID_REQUEST", "; ".join(res_errs))
        return res

    @classmethod
    def from_json(cls, text: str) -> BridgeJobResult:
        try:
            data = json.loads(text)
        except Exception as exc:
            raise BridgeProtocolError("INVALID_REQUEST", f"invalid JSON: {exc}") from None
        return cls.from_dict(data)


# ---------------------------------------------------------------------------
# 便捷构造器（统一强制诚实口径）
# ---------------------------------------------------------------------------
def unavailable_result(
    request: BridgeJobRequest,
    *,
    reasons: list[str],
    error_code: str | None = None,
    message: str | None = None,
    details: dict[str, Any] | None = None,
    honesty_note: str = "",
) -> BridgeJobResult:
    if not reasons:
        reasons = ["bridge_unavailable"]
    code = error_code or reason_to_error_code(reasons[0])
    return BridgeJobResult(
        job_id=request.job_id,
        target=request.target,
        action=request.action,
        status="unavailable",
        executed=False,
        dry_run=True,
        error_code=code,
        error_message=message or "桥接不可用（fail-closed，未执行任何 CAD 操作）。",
        reasons=list(reasons),
        details=details or {},
        honesty_note=honesty_note or "未执行任何 CAD 操作；原因见 reasons[]。",
        requires_real_machine_verification=True,
    )


def planned_result(
    request: BridgeJobRequest,
    *,
    script_plan: dict[str, Any],
    honesty_note: str = "",
) -> BridgeJobResult:
    return BridgeJobResult(
        job_id=request.job_id,
        target=request.target,
        action=request.action,
        status="planned",
        executed=False,
        dry_run=True,
        error_code=None,
        error_message=None,
        reasons=[],
        details={"script_plan": script_plan},
        honesty_note=honesty_note
        or "仅生成 dry-run 操作清单/脚本草案，未打开或驱动任何 CAD；需在装有对应 CAD 的 Windows 真机上验证。",
        requires_real_machine_verification=True,
    )


__all__ = [
    "BRIDGE_ACTIONS",
    "BRIDGE_CAPABILITY_SCHEMA",
    "BRIDGE_JOB_REQUEST_SCHEMA",
    "BRIDGE_JOB_RESULT_SCHEMA",
    "BridgeAction",
    "BridgeCapability",
    "BridgeJobRequest",
    "BridgeJobResult",
    "BridgeProtocolError",
    "CAD_TARGETS",
    "CadTarget",
    "ERROR_CODES",
    "ERROR_CODE_NAMES",
    "MAX_PATH_LEN",
    "MAX_PARAMETERS",
    "MAX_PARAM_STR_LEN",
    "PROG_IDS",
    "PROTOCOL_VERSION",
    "REASONS",
    "RESULT_STATUSES",
    "error_http_status",
    "new_job_id",
    "planned_result",
    "reason_to_error_code",
    "unavailable_result",
    "validate_parameters",
    "validate_path_text",
    "validate_script_safe_path",
]
