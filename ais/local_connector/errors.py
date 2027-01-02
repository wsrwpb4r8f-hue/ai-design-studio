"""E3 本地连接器：统一结构化错误码与 HTTP 风格状态映射（纯 stdlib）。

所有对外结果都走同一套信封：
成功 → ``{"ok": True, ..., "http_status": 200}``；
失败 → :class:`ConnectorError` → ``{"ok": False, "code": ..., "error": {...}, "http_status": ...}``。

错误消息只含文件名/相对名与字段值，**绝不回显本机绝对目录**。
"""

from __future__ import annotations

from typing import Any

# --- 适配器 / 可用性 ------------------------------------------------------- #
ADAPTER_UNAVAILABLE = "ADAPTER_UNAVAILABLE"
ENGINE_UNAVAILABLE = "ENGINE_UNAVAILABLE"
UNKNOWN_SOFTWARE = "UNKNOWN_SOFTWARE"
INVALID_REQUEST = "INVALID_REQUEST"

# --- 执行沙箱 ------------------------------------------------------------- #
COMMAND_NOT_ALLOWED = "COMMAND_NOT_ALLOWED"
SCRIPT_TOO_LARGE = "SCRIPT_TOO_LARGE"
EXEC_TIMEOUT = "EXEC_TIMEOUT"
EXEC_NETWORK_BLOCKED = "EXEC_NETWORK_BLOCKED"
EXEC_SUBPROCESS_BLOCKED = "EXEC_SUBPROCESS_BLOCKED"
EXEC_FS_BLOCKED = "EXEC_FS_BLOCKED"
EXEC_CRASH = "EXEC_CRASH"
EXEC_FAILED = "EXEC_FAILED"
IMPORT_BLOCKED = "IMPORT_BLOCKED"
SYNTAX_ERROR = "SYNTAX_ERROR"
SANDBOX_STATIC_REJECTED = "SANDBOX_STATIC_REJECTED"
GEOMETRY_EMPTY = "GEOMETRY_EMPTY"
EXPORT_FAILED = "EXPORT_FAILED"

# --- 路径安全 ------------------------------------------------------------- #
PATH_TRAVERSAL = "PATH_TRAVERSAL"
SYMLINK_BLOCKED = "SYMLINK_BLOCKED"
INVALID_PATH = "INVALID_PATH"
FILE_NOT_FOUND = "FILE_NOT_FOUND"
FILE_TOO_LARGE = "FILE_TOO_LARGE"
SAVE_FAILED = "SAVE_FAILED"

# --- 模型格式 ------------------------------------------------------------- #
UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
UNSUPPORTED_CONVERSION = "UNSUPPORTED_CONVERSION"
EMPTY_FILE = "EMPTY_FILE"
MAGIC_MISMATCH = "MAGIC_MISMATCH"
FORMAT_MISMATCH = "FORMAT_MISMATCH"
CORRUPTED_MODEL = "CORRUPTED_MODEL"
DIMENSION_OUT_OF_BOUNDS = "DIMENSION_OUT_OF_BOUNDS"
GEOMETRY_LOAD_FAILED = "GEOMETRY_LOAD_FAILED"

HTTP_STATUS_BY_CODE: dict[str, int] = {
    ADAPTER_UNAVAILABLE: 503,
    ENGINE_UNAVAILABLE: 503,
    UNKNOWN_SOFTWARE: 400,
    INVALID_REQUEST: 422,
    COMMAND_NOT_ALLOWED: 403,
    SCRIPT_TOO_LARGE: 413,
    EXEC_TIMEOUT: 504,
    EXEC_NETWORK_BLOCKED: 403,
    EXEC_SUBPROCESS_BLOCKED: 403,
    EXEC_FS_BLOCKED: 403,
    EXEC_CRASH: 500,
    EXEC_FAILED: 500,
    IMPORT_BLOCKED: 422,
    SYNTAX_ERROR: 422,
    SANDBOX_STATIC_REJECTED: 422,
    GEOMETRY_EMPTY: 422,
    EXPORT_FAILED: 500,
    PATH_TRAVERSAL: 400,
    SYMLINK_BLOCKED: 400,
    INVALID_PATH: 400,
    FILE_NOT_FOUND: 404,
    FILE_TOO_LARGE: 413,
    SAVE_FAILED: 500,
    UNSUPPORTED_FORMAT: 415,
    UNSUPPORTED_CONVERSION: 422,
    EMPTY_FILE: 422,
    MAGIC_MISMATCH: 422,
    FORMAT_MISMATCH: 422,
    CORRUPTED_MODEL: 422,
    DIMENSION_OUT_OF_BOUNDS: 422,
    GEOMETRY_LOAD_FAILED: 422,
}


def http_status_for(code: str, default: int = 422) -> int:
    """错误码 → HTTP 风格状态码（未知错误码回落到 422）。"""
    return int(HTTP_STATUS_BY_CODE.get(code, default))


class ConnectorError(Exception):
    """本地连接器结构化错误（携带稳定错误码、HTTP 风格状态码、原因与详情）。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int | None = None,
        reasons: list[str] | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.http_status = int(http_status) if http_status is not None else http_status_for(self.code)
        self.reasons = [str(r) for r in (reasons or [])]
        self.details: dict[str, Any] = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "http_status": self.http_status,
            "reasons": list(self.reasons),
        }
        if self.details:
            out["details"] = dict(self.details)
        return out

    def to_result(
        self,
        *,
        software: str | None = None,
        operation: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """把异常转为统一失败信封（不丢错误码 / 状态码 / 原因）。"""
        result: dict[str, Any] = {
            "ok": False,
            "code": self.code,
            "http_status": self.http_status,
            "message": self.message,
            "reasons": list(self.reasons),
            "error": self.to_dict(),
        }
        if software is not None:
            result["software"] = software
        if operation is not None:
            result["operation"] = operation
        if extra:
            for key, value in extra.items():
                result.setdefault(key, value)
        return result


__all__ = [
    "ADAPTER_UNAVAILABLE",
    "COMMAND_NOT_ALLOWED",
    "CORRUPTED_MODEL",
    "DIMENSION_OUT_OF_BOUNDS",
    "EMPTY_FILE",
    "ENGINE_UNAVAILABLE",
    "EXEC_CRASH",
    "EXEC_FAILED",
    "EXEC_FS_BLOCKED",
    "EXEC_NETWORK_BLOCKED",
    "EXEC_SUBPROCESS_BLOCKED",
    "EXEC_TIMEOUT",
    "EXPORT_FAILED",
    "FILE_NOT_FOUND",
    "FILE_TOO_LARGE",
    "FORMAT_MISMATCH",
    "GEOMETRY_EMPTY",
    "GEOMETRY_LOAD_FAILED",
    "HTTP_STATUS_BY_CODE",
    "IMPORT_BLOCKED",
    "INVALID_PATH",
    "INVALID_REQUEST",
    "MAGIC_MISMATCH",
    "PATH_TRAVERSAL",
    "SANDBOX_STATIC_REJECTED",
    "SAVE_FAILED",
    "SCRIPT_TOO_LARGE",
    "SYMLINK_BLOCKED",
    "SYNTAX_ERROR",
    "UNKNOWN_SOFTWARE",
    "UNSUPPORTED_CONVERSION",
    "UNSUPPORTED_FORMAT",
    "ConnectorError",
    "http_status_for",
]
