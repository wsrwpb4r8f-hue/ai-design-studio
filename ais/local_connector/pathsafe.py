"""E3 本地连接器：路径穿越 / 符号链接防护（纯 stdlib）。

所有文件访问都必须落在调用方给定的**允许根目录**内，并且是**相对路径**：

  * 拒绝 NUL 字符、绝对路径、盘符路径、``..`` 穿越段 → ``PATH_TRAVERSAL``；
  * 逐段检查符号链接（含目标解析后的 realpath 逃逸）→ ``SYMLINK_BLOCKED``；
  * 错误消息只含脱敏文件名（basename），**绝不回显本机目录**。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Union

from ais.local_connector.errors import (
    ConnectorError,
    FILE_NOT_FOUND,
    INVALID_PATH,
    PATH_TRAVERSAL,
    SYMLINK_BLOCKED,
)

PathLike = Union[str, "os.PathLike[str]"]


def _basename_redacted(candidate: str) -> str:
    cleaned = str(candidate).replace("\\", "/").rstrip("/")
    base = cleaned.rsplit("/", 1)[-1]
    return base or "<empty>"


def is_within_root(root: str, resolved: str) -> bool:
    """真实路径 ``resolved`` 是否等于 / 位于 ``root``（均为 realpath）之内。"""
    r = os.path.normcase(os.path.normpath(root))
    p = os.path.normcase(os.path.normpath(resolved))
    if p == r:
        return True
    if not r.endswith(os.sep):
        r = r + os.sep
    return p.startswith(r)


def ensure_within_root(
    root: str | os.PathLike[str],
    candidate: PathLike,
    *,
    must_exist: bool = False,
    error_code_not_found: str = FILE_NOT_FOUND,
) -> str:
    """把相对路径 ``candidate`` 安全解析到 ``root`` 之内，返回绝对真实路径。

    - ``root`` 必须是一个已存在的目录（不存在则 ``INVALID_PATH``）；
    - ``candidate`` 必须是相对路径：绝对路径 / ``..`` 段 → ``PATH_TRAVERSAL``；
    - 途经任何符号链接（或解析后逃出 root）→ ``SYMLINK_BLOCKED``；
    - 错误消息只含脱敏 basename，绝不泄露本机目录。
    """
    root_str = os.path.realpath(os.fspath(root))
    if not os.path.isdir(root_str):
        raise ConnectorError(INVALID_PATH, "allowed root directory is not available", details={"root": "<redacted>"})

    if not isinstance(candidate, (str, os.PathLike)):
        raise ConnectorError(INVALID_PATH, "path must be a string or path-like object")
    raw = os.fspath(candidate)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str) or not raw.strip():
        raise ConnectorError(INVALID_PATH, "path must be a non-empty relative string")
    if "\x00" in raw:
        raise ConnectorError(PATH_TRAVERSAL, "NUL byte in path is rejected", reasons=["nul_byte"])

    shown = _basename_redacted(raw)
    normalized = raw.replace("\\", "/")
    if normalized.startswith("/") or os.path.isabs(raw):
        raise ConnectorError(
            PATH_TRAVERSAL,
            f"absolute path is rejected: {shown!r}; relative path inside the allowed root is required",
            reasons=["absolute_path"],
            details={"name": shown},
        )
    if len(normalized) >= 2 and normalized[1] == ":":
        raise ConnectorError(
            PATH_TRAVERSAL,
            f"drive-qualified path is rejected: {shown!r}",
            reasons=["drive_path"],
            details={"name": shown},
        )

    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts:
        raise ConnectorError(INVALID_PATH, "path resolves to the root directory itself", details={"name": shown})
    if any(p == ".." for p in parts):
        raise ConnectorError(
            PATH_TRAVERSAL,
            f"path traversal segment '..' is rejected: {shown!r}",
            reasons=["dotdot_segment"],
            details={"name": shown},
        )

    current = root_str
    for part in parts:
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise ConnectorError(
                SYMLINK_BLOCKED,
                f"symbolic link is rejected: {shown!r}",
                reasons=["symlink_component"],
                details={"name": shown},
            )

    resolved = os.path.realpath(current)
    if not is_within_root(root_str, resolved):
        raise ConnectorError(
            SYMLINK_BLOCKED,
            f"path escapes the allowed root after resolution: {shown!r}",
            reasons=["realpath_escape"],
            details={"name": shown},
        )
    if must_exist and not os.path.exists(resolved):
        raise ConnectorError(
            error_code_not_found,
            f"file not found: {shown!r}",
            details={"name": shown},
        )
    return resolved


def relative_inside_root(root: str | os.PathLike[str], resolved: str) -> str:
    """返回 ``resolved`` 相对 ``root`` 的 POSIX 风格相对路径（供结果/审计显示，无绝对目录）。"""
    rel = os.path.relpath(resolved, os.path.realpath(os.fspath(root)))
    return rel.replace(os.sep, "/")


__all__ = [
    "ensure_within_root",
    "is_within_root",
    "relative_inside_root",
]
