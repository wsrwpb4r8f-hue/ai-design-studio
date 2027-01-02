"""E3 本地连接器补齐（模块 H）：8 款软件统一探测 + 统一适配器契约 + 安全沙箱 + 模型闭环。

纯本地库（零新依赖、零外呼、零挂载路由），配套审计文档
``docs/E3_LOCAL_CONNECTOR_AUDIT.md`` 与单测 ``tests/unit/test_e3_local_connector.py``。
"""

from ais.local_connector.adapters import (
    Build123dAdapter,
    ExternalSoftwareAdapter,
    LocalSoftwareAdapter,
    get_adapter,
    get_all_adapters,
    to_http,
)
from ais.local_connector.audit import ExecutionAuditLog, sha256_hex
from ais.local_connector.errors import ConnectorError
from ais.local_connector.models import (
    export_model_bytes,
    open_model,
    open_model_bytes,
    save_model,
    sniff_format,
)
from ais.local_connector.probe import (
    SOFTWARE_NAMES,
    SOFTWARE_SPECS,
    SoftwareProbeResult,
    probe_all_software,
    probe_software,
)
from ais.local_connector.sandbox import (
    ALLOWED_ARTIFACT_FORMATS,
    COMMAND_WHITELIST,
    execute_script_sandboxed,
    minimal_child_env,
)

MODULE_NAME = "e3_local_connector"
MOUNTED_IN_SERVER = False

__all__ = [
    "ALLOWED_ARTIFACT_FORMATS",
    "COMMAND_WHITELIST",
    "MOUNTED_IN_SERVER",
    "MODULE_NAME",
    "SOFTWARE_NAMES",
    "SOFTWARE_SPECS",
    "Build123dAdapter",
    "ConnectorError",
    "ExecutionAuditLog",
    "ExternalSoftwareAdapter",
    "LocalSoftwareAdapter",
    "SoftwareProbeResult",
    "execute_script_sandboxed",
    "export_model_bytes",
    "get_adapter",
    "get_all_adapters",
    "minimal_child_env",
    "open_model",
    "open_model_bytes",
    "probe_all_software",
    "probe_software",
    "save_model",
    "sha256_hex",
    "sniff_format",
    "to_http",
]
