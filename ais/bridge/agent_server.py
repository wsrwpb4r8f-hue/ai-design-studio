"""可选 Local Bridge Agent 路由契约（Phase 4 第一棒）。

**安全边界（已写成可测校验，见 ``tests/unit/test_phase4_cad_bridge.py``）**：
  * 只允许绑定回环地址 ``127.0.0.1``（其他任何地址 → ``BIND_ADDRESS_NOT_ALLOWED``）；
  * 强随机配对 token（``secrets.token_urlsafe(32)``）+ 恒时比较（``hmac.compare_digest``），
    缺 token → ``TOKEN_REQUIRED``，错 token → ``INVALID_TOKEN``；
  * 路径白名单：所有输入/输出路径必须解析后落在 ``allowed_roots`` 内（防 ``..`` 穿越 +
    符号链接逃逸），否则 ``PATH_TRAVERSAL_DETECTED`` / ``PATH_NOT_ALLOWED``；
  * 命令参数白名单 + 扁平标量 + 注入字符拒绝 → ``COMMAND_REJECTED``；
  * **默认关闭、不自动启动**：``AgentConfig.enabled=False``、``execution_enabled=False``，
    模块导入与实例化都不会监听端口或起后台线程；只有显式启用后才处理 ``status`` /
    dry-run ``plan``；真实执行仍需 ``execution_enabled=True`` 且在装有 CAD 的 Windows 真机
    探测可用，否则 fail-closed。

本模块只提供路由契约（``handle(route, payload, token=...)``），**不实现/不启动网络监听**。
"""

from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ais.bridge.autocad import AutoCADBridge
from ais.bridge.probe import probe_all
from ais.bridge.protocol import (
    BridgeJobRequest,
    BridgeProtocolError,
    CAD_TARGETS,
    validate_parameters,
    validate_path_text,
)
from ais.bridge.solidworks import SolidWorksBridge

AGENT_CONTRACT_VERSION = "agent.v1"
LOOPBACK_HOST = "127.0.0.1"
TOKEN_BYTES = 32

AGENT_ROUTES: dict[str, dict[str, str]] = {
    "status": {"method": "GET", "path": "/agent/v1/status", "description": "只读探测本机 CAD 环境"} ,
    "plan": {"method": "POST", "path": "/agent/v1/plan", "description": "生成 dry-run 操作清单/脚本草案（永不执行）"},
    "jobs": {"method": "POST", "path": "/agent/v1/jobs", "description": "类型化任务（默认关闭，fail-closed）"},
}

# 每个 (target, action) 允许的命令参数键（类型化命令白名单）。
ALLOWED_PARAMETER_KEYS: dict[tuple[str, str], frozenset[str]] = {
    ("solidworks", "probe"): frozenset(),
    ("solidworks", "import_step"): frozenset({"configuration", "display_name"}),
    ("solidworks", "export_pdf"): frozenset({"pdf_template", "quality"}),
    ("solidworks", "open_drawing"): frozenset({"configuration"}),
    ("solidworks", "batch_script"): frozenset(),
    ("autocad", "probe"): frozenset(),
    ("autocad", "open_drawing"): frozenset({"read_only"}),
    ("autocad", "export_pdf"): frozenset({"plot_config", "page_setup", "ctb"}),
    ("autocad", "batch_script"): frozenset({"template"}),
}

_PLAN_OR_JOB_KEYS = frozenset(
    {"target", "action", "source_path", "output_path", "parameters", "dry_run", "job_id", "requested_by"}
)


def generate_pairing_token() -> str:
    """生成强随机配对 token（32 字节熵，URL-safe 文本）。"""
    return secrets.token_urlsafe(TOKEN_BYTES)


def validate_bind_host(host: Any) -> str:
    """Local Agent 只允许绑定 127.0.0.1（严格匹配，不接受 0.0.0.0/::/局域网地址）。"""
    if host != LOOPBACK_HOST:
        raise BridgeProtocolError(
            "BIND_ADDRESS_NOT_ALLOWED",
            f"local bridge agent 只允许绑定 {LOOPBACK_HOST}，拒绝 {host!r}",
            field="host",
            allowed_host=LOOPBACK_HOST,
        )
    return LOOPBACK_HOST


def verify_token(provided: Any, expected: Any) -> bool:
    """恒时比较配对 token；缺失/错误分别报 TOKEN_REQUIRED / INVALID_TOKEN。"""
    if provided is None or (isinstance(provided, str) and not provided.strip()):
        raise BridgeProtocolError("TOKEN_REQUIRED", "缺少配对 token（Authorization: Bearer <token> 或 X-Bridge-Token）。")
    if not isinstance(provided, str) or not isinstance(expected, str) or not expected:
        raise BridgeProtocolError("INVALID_TOKEN", "配对 token 不正确。")
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise BridgeProtocolError("INVALID_TOKEN", "配对 token 不正确。")
    return True


def extract_bearer_token(header_value: Any) -> str | None:
    """从 ``Authorization: Bearer <token>`` 头里提取 token；格式不对返回 None。"""
    if not isinstance(header_value, str):
        return None
    parts = header_value.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
        return parts[1].strip()
    return None


def validate_allowed_path(raw_path: Any, allowed_roots: tuple[str, ...] | list[str], *, field_name: str = "path") -> Path:
    """路径白名单校验：协议文本校验 + ``resolve()`` 后必须落在允许根目录内（防穿越/符号链接逃逸）。"""
    text = validate_path_text(raw_path, field_name=field_name)
    if not allowed_roots:
        raise BridgeProtocolError("PATH_NOT_ALLOWED", f"未配置允许的目录白名单（allowed_roots），拒绝 {field_name}。", field=field_name)
    p = Path(text)
    if not p.is_absolute():
        raise BridgeProtocolError("PATH_NOT_ALLOWED", f"{field_name} must be an absolute path inside allowed_roots", field=field_name)
    resolved = p.resolve()
    for root in allowed_roots:
        try:
            root_resolved = Path(root).resolve()
        except Exception:
            continue
        # 拒绝把文件系统根目录（/ 或 C:\）当白名单根（等于不设防）。
        if root_resolved == root_resolved.parent:
            continue
        if resolved == root_resolved or root_resolved in resolved.parents:
            return resolved
    raise BridgeProtocolError(
        "PATH_NOT_ALLOWED",
        f"{field_name} resolves outside the allowed roots {[str(r) for r in allowed_roots]}",
        field=field_name,
    )


def validate_agent_parameters(target: str, action: str, parameters: Any) -> dict[str, Any]:
    """按 ``(target, action)`` 白名单校验命令参数（拒绝未知键与注入字符）。"""
    if target not in CAD_TARGETS:
        raise BridgeProtocolError("INVALID_TARGET", f"target must be one of {list(CAD_TARGETS)}, got {target!r}", field="target")
    allowed = ALLOWED_PARAMETER_KEYS.get((target, action), frozenset())
    return validate_parameters(parameters, allowed_keys=allowed)


@dataclass
class AgentConfig:
    host: str = LOOPBACK_HOST
    port: int = 0
    enabled: bool = False  # 默认关闭：不自动启动
    execution_enabled: bool = False  # 真实执行默认关闭（fail-closed）
    token: str = field(default_factory=generate_pairing_token)
    allowed_roots: tuple[str, ...] = ()
    require_token: bool = True

    def __post_init__(self) -> None:
        validate_bind_host(self.host)
        if isinstance(self.port, bool) or not isinstance(self.port, int) or not (0 <= self.port <= 65535):
            raise BridgeProtocolError("INVALID_REQUEST", f"invalid port {self.port!r}", field="port")
        if not isinstance(self.token, str) or len(self.token) < 32:
            raise BridgeProtocolError("INVALID_REQUEST", "pairing token must be at least 32 characters", field="token")
        self.allowed_roots = tuple(str(r) for r in (self.allowed_roots or ()))


class LocalBridgeAgent:
    """Local Bridge Agent 路由契约（默认关闭，不自动启动，不监听端口）。"""

    def __init__(
        self,
        config: AgentConfig | None = None,
        *,
        bridges: dict[str, Any] | None = None,
        probe_provider: Any | None = None,
    ) -> None:
        self.config = config or AgentConfig()
        self._bridges: dict[str, Any] = bridges or {"solidworks": SolidWorksBridge(), "autocad": AutoCADBridge()}
        self._probe_provider = probe_provider or probe_all

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    def describe(self) -> dict[str, Any]:
        """可公开的配置摘要（绝不回显 token 本身）。"""
        return {
            "agent": "local-cad-bridge-agent",
            "contract_version": AGENT_CONTRACT_VERSION,
            "enabled": bool(self.config.enabled),
            "execution_enabled": bool(self.config.execution_enabled),
            "auto_start": False,
            "listens_on_network": False,
            "bind_host": self.config.host,
            "port": int(self.config.port),
            "token_required": bool(self.config.require_token),
            "token_issued": bool(self.config.token),
            "allowed_roots": list(self.config.allowed_roots),
            "routes": {k: dict(v) for k, v in AGENT_ROUTES.items()},
            "script_execution_default": "disabled",
            "honesty_note": "Local Bridge Agent 默认关闭、不自动启动；启用后也只处理回环请求，且真实执行需在装有 CAD 的 Windows 真机探测可用。",
        }

    def start(self) -> None:
        """本阶段不启动任何监听/后台进程（只提供路由契约）。"""
        raise BridgeProtocolError(
            "BRIDGE_DISABLED",
            "本阶段 Local Bridge Agent 只提供路由契约，不自动启动监听；如需真机启用需用户显式安装并授权。",
        )

    # -- routes ------------------------------------------------------------
    def handle(self, route: str, payload: dict[str, Any] | None = None, *, token: Any = None) -> dict[str, Any]:
        if not self.config.enabled:
            raise BridgeProtocolError(
                "BRIDGE_DISABLED",
                "local bridge agent 默认关闭（AgentConfig.enabled=False），不自动启动也不接受请求。",
                reason="agent_disabled",
            )
        if self.config.require_token:
            verify_token(token, self.config.token)
        if route == "status":
            report = self._probe_provider()
            return {
                "ok": True,
                "executed": False,
                "dry_run": True,
                "agent": self.describe(),
                "probe": report,
            }
        if route == "plan":
            return self._handle_plan(payload or {})
        if route == "jobs":
            return self._handle_job(payload or {})
        raise BridgeProtocolError("INVALID_REQUEST", f"unknown agent route {route!r}; known routes: {sorted(AGENT_ROUTES)}")

    def _build_request(self, payload: Any, *, dry_run: bool, enforce_roots: bool) -> BridgeJobRequest:
        if not isinstance(payload, dict):
            raise BridgeProtocolError("INVALID_REQUEST", "payload must be a JSON object")
        unknown = set(payload) - _PLAN_OR_JOB_KEYS
        if unknown:
            raise BridgeProtocolError("INVALID_REQUEST", f"unknown payload fields: {sorted(unknown)}")
        target = payload.get("target")
        action = payload.get("action")
        if target not in CAD_TARGETS:
            raise BridgeProtocolError("INVALID_TARGET", f"target must be one of {list(CAD_TARGETS)}, got {target!r}", field="target")
        if action not in ("probe", "import_step", "open_drawing", "export_pdf", "batch_script"):
            raise BridgeProtocolError("INVALID_ACTION", f"invalid action {action!r}", field="action")

        source_path = payload.get("source_path")
        output_path = payload.get("output_path")
        if enforce_roots:
            if source_path is not None:
                source_path = str(validate_allowed_path(source_path, self.config.allowed_roots, field_name="source_path"))
            if output_path is not None:
                output_path = str(validate_allowed_path(output_path, self.config.allowed_roots, field_name="output_path"))
        else:  # pragma: no cover - plan/job 路由始终 enforce_roots=True
            if source_path is not None:
                source_path = validate_path_text(source_path, field_name="source_path")
            if output_path is not None:
                output_path = validate_path_text(output_path, field_name="output_path")

        parameters = validate_agent_parameters(target, action, payload.get("parameters"))
        if action not in ("probe",) and not source_path:
            raise BridgeProtocolError("INVALID_REQUEST", f"action {action!r} requires source_path", field="source_path")

        req_data: dict[str, Any] = {
            "target": target,
            "action": action,
            "source_path": source_path,
            "output_path": output_path,
            "parameters": parameters,
            "dry_run": bool(dry_run),
        }
        if payload.get("job_id") is not None:
            req_data["job_id"] = payload["job_id"]
        if payload.get("requested_by") is not None:
            req_data["requested_by"] = payload["requested_by"]
        return BridgeJobRequest.from_dict(req_data)

    def _handle_plan(self, payload: Any) -> dict[str, Any]:
        if isinstance(payload, dict) and payload.get("dry_run") is False:
            raise BridgeProtocolError("INVALID_REQUEST", "agent plan route only allows dry_run=true; use jobs for execution (disabled by default)")
        req = self._build_request(payload, dry_run=True, enforce_roots=True)
        bridge = self._bridges[req.target]
        result = bridge.execute(req, allow_execute=False)
        return {"ok": True, "executed": False, "dry_run": True, "result": result.to_dict()}

    def _handle_job(self, payload: Any) -> dict[str, Any]:
        if not self.config.execution_enabled:
            raise BridgeProtocolError(
                "BRIDGE_DISABLED",
                "local bridge agent 真实执行默认关闭（execution_enabled=False）；仅允许 dry-run plan。",
                reason="bridge_execution_disabled",
            )
        req = self._build_request(payload, dry_run=False, enforce_roots=True)
        bridge = self._bridges[req.target]
        result = bridge.execute(req, allow_execute=True)
        return {"ok": result.status == "ok", "executed": result.executed, "dry_run": False, "result": result.to_dict()}


__all__ = [
    "AGENT_CONTRACT_VERSION",
    "AGENT_ROUTES",
    "ALLOWED_PARAMETER_KEYS",
    "AgentConfig",
    "LOOPBACK_HOST",
    "LocalBridgeAgent",
    "TOKEN_BYTES",
    "extract_bearer_token",
    "generate_pairing_token",
    "validate_agent_parameters",
    "validate_allowed_path",
    "validate_bind_host",
    "verify_token",
]
