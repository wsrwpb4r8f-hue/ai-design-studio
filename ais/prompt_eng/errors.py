"""D2 提示词工程（模块 B）：结构化错误与状态码口径。

纯 stdlib，确定性规则引擎；无网络、无 LLM、无仿真、无新依赖。
"""

from __future__ import annotations

from typing import Any

__all__ = ["PromptEngError", "ERROR_HTTP_STATUS"]

# 错误码 → 建议 HTTP 状态码（API 层统一按此映射；引擎层不依赖 FastAPI）
ERROR_HTTP_STATUS: dict[str, int] = {
    "INVALID_ORIGINAL_TEXT": 422,
    "INVALID_STATE": 422,
    "INVALID_INSTRUCTION": 422,
    "INVALID_TARGET": 422,
    "INVALID_BODY": 400,
    "INVALID_SESSION_ID": 400,
    "REVISION_NOT_FOUND": 404,
    "SESSION_NOT_FOUND": 404,
    "TURN_NOT_FOUND": 404,
    "SESSION_EXISTS": 409,
    "NO_PENDING_CONFIRMATION": 409,
    "CONFIRMATION_NOT_FOUND": 409,
    "CONFIRMATION_MISMATCH": 409,
    "STALE_CONFIRMATION": 409,
    "ALREADY_AT_TURN": 409,
    "NO_PREVIOUS_TURN": 409,
}


class PromptEngError(ValueError):
    """D2 提示词工程结构化异常（code / message / details / http_status）。"""

    def __init__(self, code: str, message: str, *, http_status: int | None = None, **details: Any) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = str(code)
        self.message = str(message)
        self.http_status = int(http_status if http_status is not None else ERROR_HTTP_STATUS.get(code, 422))
        self.details: dict[str, Any] = dict(details)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        out.update(self.details)
        return out
