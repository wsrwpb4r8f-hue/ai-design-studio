"""选项 B 第四棒：动画 / 渲染 / Blender 导出框架 —— 结构化错误类型。

与 Phase 2/3/4 的已有模块纪律一致：所有可预期的失败都用结构化错误返回
``{code, message, ...details}``，**绝不返回假几何 / 假图像 / 假视频**。
"""

from __future__ import annotations

from typing import Any


class RenderError(ValueError):
    """渲染 / 动画 / Blender 导出框架的结构化错误（`ValueError` 子类）。"""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details: dict[str, Any] = dict(details)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        out.update(self.details)
        return out

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"RenderError(code={self.code!r}, message={self.message!r})"


__all__ = ["RenderError"]
