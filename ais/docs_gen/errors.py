"""D4 工程文档补齐：结构化错误类型。

所有库层 / API 层错误都带机器可读 ``code``、可读 ``message`` 与可选 ``details``；
绝不对非法输入静默夹值或伪造输出。
"""

from __future__ import annotations

from typing import Any


class DocsGenError(ValueError):
    """工程文档生成输入非法 / 几何无法解析 / 截面或局部区域为空等可预期错误。"""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        out.update(self.details)
        return out


__all__ = ["DocsGenError"]
