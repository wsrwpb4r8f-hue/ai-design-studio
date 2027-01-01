"""Phase 4 第一棒：SolidWorks / AutoCAD Local Agent 桥接框架。

跨平台协议 + 诚实探测 + COM 适配骨架 + dry-run 脚本/命令清单生成。
本包在 Linux / 无桌面 CAD 环境下**不会**假装驱动任何 CAD：
所有不可用情形一律 ``status="unavailable"`` 并带完整 ``reasons[]``。
"""

from __future__ import annotations

from ais.bridge.agent_server import (
    AGENT_ROUTES,
    AgentConfig,
    LOOPBACK_HOST,
    LocalBridgeAgent,
    generate_pairing_token,
    validate_allowed_path,
    validate_bind_host,
    verify_token,
)
from ais.bridge.autocad import AutoCADBridge, generate_autocad_script
from ais.bridge.probe import probe_all, probe_capability
from ais.bridge.protocol import (
    BRIDGE_ACTIONS,
    CAD_TARGETS,
    ERROR_CODES,
    PROG_IDS,
    PROTOCOL_VERSION,
    BridgeCapability,
    BridgeJobRequest,
    BridgeJobResult,
    BridgeProtocolError,
)
from ais.bridge.solidworks import SolidWorksBridge, generate_solidworks_macro

__all__ = [
    "AGENT_ROUTES",
    "AgentConfig",
    "AutoCADBridge",
    "BRIDGE_ACTIONS",
    "BridgeCapability",
    "BridgeJobRequest",
    "BridgeJobResult",
    "BridgeProtocolError",
    "CAD_TARGETS",
    "ERROR_CODES",
    "LOOPBACK_HOST",
    "LocalBridgeAgent",
    "PROG_IDS",
    "PROTOCOL_VERSION",
    "SolidWorksBridge",
    "generate_autocad_script",
    "generate_pairing_token",
    "generate_solidworks_macro",
    "probe_all",
    "probe_capability",
    "validate_allowed_path",
    "validate_bind_host",
    "verify_token",
]
