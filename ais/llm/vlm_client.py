"""厂商无关的 VLM（视觉模型）图片识别接口契约 + Gemini / OpenAI-compatible 适配器。

⚠️ 声明
--------
本模块**只实现接口契约与请求/响应适配层**；配套单测
``tests/unit/test_vlm_client_contract.py`` 是**纯 mock 契约测试**（注入 stub transport，
零真实网络调用、零真实 VLM 调用）。本仓库自身**尚未做真图在线调用冒烟**（待 Gemini Key 到位）。
#205（2026-12-31）外部合作端 Gemini 连接器的真冒烟（1000×700 安装板工程图：
``gemini-flash-lite-latest`` 2.2s 读全 4/4 标注；同批 ``gemini-flash-latest`` 与
``gemini-3.5-flash`` 返回 ``503 UNAVAILABLE`` high demand）**仅证看图连通，不等于图纸转
PartSpec 已达标**；根据这次实测，本模块补上有序**模型回退链**（见下）。

设计要点（详见 ``docs/VLM_PROVIDER_CONTRACT.md``）
--------------------------------------------------
* 厂商无关的 ``VLMProvider`` 协议：``describe()`` 报告状态（绝不含 API Key），
  ``recognize(images, text=...)`` 返回统一的 ``VLMResult``。
* ``GeminiVLMClient``：Gemini 原生 ``inlineData`` base64 图片块，免费线优先，
  默认模型 ``gemini-2.5-flash``（``AIS_VLM_MODEL`` 可配置）；API Key 放
  ``x-goog-api-key`` 请求头（绝不进 URL）。
* **有序模型回退链（model fallback chain）**：``VLMConfig.model`` 仍是链首单值（向后兼容），
  ``fallback_models`` 是有序备选（缺省为 ``DEFAULT_GEMINI_FALLBACK_MODELS``——按 #205 实测把
  ``gemini-flash-lite-latest`` 排第一，可用 ``AIS_VLM_FALLBACK_MODELS`` 覆盖或置空禁用）；
  有效链 ``config.model_chain`` = 去重保序、最长 ``MAX_MODEL_CHAIN_LENGTH`` 个模型。
  仅对**可重试瞬态错误**（503/429/408/5xx/超时/网络抖动）按链顺序换下一个模型；
  **非瞬态错误**（400/401/403、信封/JSON 不可解析、安全拦截、合同违规、图片校验失败）
  按原策略立即处理、不跨模型掩盖。总尝试数 = ``1 + max_retries``（默认 3，硬上限 4）。
  ``VLMResult`` 与错误 ``details`` 显式记录 ``model_used``、``model_attempted_chain``、
  ``model_failures``（每个失败模型的脱敏状态码/分类），绝不记录 Key 或图片 base64。
* ``OpenAICompatVLMClient``：``image_url`` data URI 备用适配器（``/chat/completions``）。
* ``build_vlm_client()``：**无 Key 时返回显式 ``real_vlm_connected=False`` 的
  ``UnavailableVLMClient``**，调用 ``recognize()`` 诚实抛 ``VLMNotConfiguredError``，
  绝不假装连通、绝不发请求。**不读取、不使用 ``MEGASEEK_API_KEY``**（MegaSeek 当前
  文档未见图片块，不作默认视觉后端）。
* 输出强校验：模型返回的 JSON 必须通过 ``check_vlm_output()`` ——
  ``evidence[]`` 非空且 ``evidence_ref`` 可解析；``parameters[]`` 一律
  ``source="image_estimate"`` 且带 ``confidence``/``evidence_ref``；
  ``confirmed`` 强制为 ``false``（只有用户能确认）；随后交给既有
  ``ais.spec.v2_compat.validate_v2_spec`` / ``downgrade_v2_to_v1`` 门禁：
  低置信（<0.80）critical 项或任何未确认 critical 估算 → ``needs_clarification``、
  ``blocks_codegen=True``、``v1_spec=None``，**绝不硬猜尺寸**；可安全对接
  ``ais.spec.v2_clarify.apply_clarification_reply`` / ``run_mock_clarification_session``。
* 脱敏：API Key 只出现在请求头里（不打印）；请求头日志只记 ``sha256:<8 hex>``；
  不打印/记录任何图片字节或 base64；异常正文里出现的 Key 与图片 base64 一律替换为
  ``[REDACTED]`` / ``[IMAGE_REDACTED]``；``VLMConfig`` 的 ``repr`` 与 ``safe_dict()``
  不含 Key。

零新依赖：只用标准库（``urllib``/``base64``/``hashlib``/``json``/``logging``）与仓库既有
纯函数模块（``ais.llm.redact``、``ais.llm.json_extract``、``ais.spec.v2_compat``）。
不修改 ``ais/llm/prompts.py`` 与 ``docs/schema/prompt_lock.m3_v2.json``；本模块的识别
指令是独立提示词 ``VLM_PROMPT_VERSION = "vlm-part-spec-v2-v1"``。
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import logging
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence, runtime_checkable

from ais.llm.client import DEFAULT_USER_AGENT
from ais.llm.json_extract import JSONParseError, parse_json_strict
from ais.llm.redact import install_redacting_filter, redact_headers, redact_text
from ais.spec.v2_compat import (
    DEFAULT_CONFIDENCE_THRESHOLD,
    ClarificationQuestion,
    DowngradeResult,
    V2ValidationResult,
    downgrade_v2_to_v1,
    validate_v2_spec,
)

__all__ = [
    "ALLOWED_IMAGE_MIME_TYPES",
    "ALLOWED_VIEW_TYPES",
    "DEFAULT_GEMINI_BASE_URL",
    "DEFAULT_GEMINI_FALLBACK_MODELS",
    "DEFAULT_GEMINI_MODEL",
    "DEFAULT_GEMINI_MODEL_CHAIN",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_OPENAI_BASE_URL",
    "DEFAULT_OPENAI_MODEL",
    "GeminiVLMClient",
    "MAX_IMAGE_BYTES",
    "MAX_MODEL_CHAIN_LENGTH",
    "MAX_RETRIES_HARD_CAP",
    "OpenAICompatVLMClient",
    "REJECTED_IMAGE_MIME_TYPES",
    "UnavailableVLMClient",
    "VLM_CONTRACT_VERSION",
    "VLM_PROMPT_VERSION",
    "VLMConfig",
    "VLMConfigError",
    "VLMContentBlockedError",
    "VLMError",
    "VLMHTTPError",
    "VLMImage",
    "VLMInvalidImageError",
    "VLMNotConfiguredError",
    "VLMOutputCheck",
    "VLMProvider",
    "VLMResponseError",
    "VLMResult",
    "VLMTransportError",
    "build_vlm_client",
    "check_vlm_output",
    "classify_http_status",
    "sniff_image_magic",
    "validate_vlm_image",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
LOGGER_NAME = "ais.llm.vlm"
VLM_CONTRACT_VERSION = "vlm-provider-contract-1"
VLM_PROMPT_VERSION = "vlm-part-spec-v2-v1"

#: 与 W4 上传契约一致：单张图片硬上限 10 MiB（超限前置拒绝，绝不发给厂商）。
MAX_IMAGE_BYTES = 10 * 1024 * 1024
ALLOWED_IMAGE_MIME_TYPES: tuple[str, ...] = ("image/png", "image/jpeg", "image/webp")
REJECTED_IMAGE_MIME_TYPES: tuple[str, ...] = (
    "image/svg+xml",
    "text/html",
    "application/xhtml+xml",
    "application/xml",
    "text/xml",
    "application/javascript",
    "text/javascript",
)
ALLOWED_VIEW_TYPES: tuple[str, ...] = (
    "front",
    "top",
    "right",
    "left",
    "bottom",
    "back",
    "iso",
    "dimensioned_photo",
    "section",
    "other",
)

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"  # 免费线优先，可用 AIS_VLM_MODEL 覆盖
#: #205 实测（2026-12-31，外部合作端 Gemini 连接器，1000×700 安装板工程图）：
#: ``gemini-flash-lite-latest`` 2.2s 读全 4/4 标注；同批 ``gemini-flash-latest`` 与
#: ``gemini-3.5-flash`` 返回 ``503 UNAVAILABLE``（high demand）。默认回退链据此把
#: lite 排在第一位，但始终可配置（``VLMConfig.fallback_models`` /
#: ``AIS_VLM_FALLBACK_MODELS``），不是写死的唯一模型名。
DEFAULT_GEMINI_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
    "gemini-3.5-flash",
)
DEFAULT_GEMINI_MODEL_CHAIN: tuple[str, ...] = (DEFAULT_GEMINI_MODEL, *DEFAULT_GEMINI_FALLBACK_MODELS)
MAX_MODEL_CHAIN_LENGTH = 4  # 有效链（model + fallbacks）最多 4 个不同模型，超出截断
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"

DEFAULT_TIMEOUT_SECONDS = 90.0
DEFAULT_MAX_OUTPUT_TOKENS = 4096
DEFAULT_MAX_RETRIES = 2  # 首次调用之后最多再重试 2 次（总尝试 ≤ 3）
MAX_RETRIES_HARD_CAP = 3  # 硬上限：最多再重试 3 次（总尝试 ≤ 4），配置更大也被钳制
DEFAULT_TEMPERATURE = 0.0
DEFAULT_RETRY_BACKOFF_SECONDS = 0.5
MAX_USER_TEXT_CHARS = 2000
MAX_FILENAME_CHARS = 200
MAX_IMAGE_ID_CHARS = 100

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_RIFF_TAG = b"RIFF"
_WEBP_TAG = b"WEBP"
_XSS_MARKERS: tuple[bytes, ...] = (
    b"<svg",
    b"<script",
    b"<?xml",
    b"<!doctype",
    b"<html",
    b"<iframe",
    b"<body",
    b"javascript:",
    b"onload=",
    b"onerror=",
)

#: Gemini 内容被安全策略拦截的 finishReason（不重试，不是网络错误）。
_BLOCKED_GEMINI_FINISH_REASONS = frozenset(
    {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "RECITATION", "SPII", "IMAGE_SAFETY"}
)

#: 独立于 m3-v2 锁定提示词的 VLM 识别指令（只要求 PartSpec v2.0 JSON + evidence/confidence）。
VLM_SYSTEM_INSTRUCTION = (
    "你是工程图/产品照片转 CAD 规格的视觉识别器。只输出一个 PartSpec v2.0 JSON 对象，"
    "不要输出 Markdown 代码围栏或任何解释文字。\n"
    "硬性规则：\n"
    "1. schema_version 固定为 \"2.0\"；input_mode 为 \"image\"（仅图片）或 \"text_and_image\"（图片+用户补充文字）。\n"
    "2. 必须给出非空 evidence[]：每条含 id（如 \"E1\"、\"E2\"）、image_id（必须与输入图片的 image_id 一致）、"
    "view_type（front/top/right/left/bottom/back/iso/dimensioned_photo/section/other 之一），"
    "可选 bbox_norm（x1/y1/x2/y2 均在 0..1 且 x2>x1、y2>y1）与 note（≤300 字）。\n"
    "3. parameters[] 中每个数值一律 source=\"image_estimate\"，并必须带 confidence（0.0..1.0 小数）、"
    "evidence_ref（必须命中 evidence[].id）与 estimate_note（估算依据，≤300 字）。"
    "constraints[] 中来自图片的约束用 source=\"image_estimate\" 并带同样的 confidence/evidence_ref；"
    "纯工程默认约束（非图片读数）可用 source=\"ai_default\"（不带 confidence）。\n"
    f"4. 严禁把图上看不清、被遮挡、多视图冲突或无标尺的尺寸猜成高置信度：读不准就把 confidence 标到 "
    f"{DEFAULT_CONFIDENCE_THRESHOLD:.2f} 以下，并在 open_questions 登记 "
    "blocking=true、status=\"open\"、reason=unreadable/ambiguous/occluded/no_scale；"
    "不得编造图中没有标注的精确尺寸。critical 项（关键尺寸）与 secondary 项（次要尺寸）用 criticality 区分。\n"
    "5. confirmed 一律 false（是否确认由用户决定，视觉模型无权确认）。\n"
    "6. 顶层字段：schema_version、input_mode、part_type、title、summary、parameters、constraints、"
    "features、assumptions、open_questions（image 模式还需 evidence）。只返回 JSON。"
)


# ---------------------------------------------------------------------------
# Errors（分类 + 重试语义）
# ---------------------------------------------------------------------------
class VLMError(RuntimeError):
    """VLM 调用层基础异常（携带分类 code、是否可重试、HTTP 状态）。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "vlm_error",
        retryable: bool = False,
        status: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.status = status
        self.details = dict(details or {})

    @property
    def category(self) -> str:
        return self.code


class VLMConfigError(VLMError):
    def __init__(self, message: str, **kwargs: Any) -> None:
        kwargs.setdefault("code", "vlm_config_error")
        kwargs.setdefault("retryable", False)
        super().__init__(message, **kwargs)


class VLMNotConfiguredError(VLMConfigError):
    """无 Key / 未配置 provider：诚实报告 ``real_vlm_connected=false``，绝不假装连通。"""

    real_vlm_connected = False

    def __init__(
        self,
        message: str | None = None,
        *,
        provider: str = "none",
        reason: str = "",
        **kwargs: Any,
    ) -> None:
        msg = message or (
            "VLM provider is not configured (no API key); real_vlm_connected=false; no request was sent"
        )
        if "real_vlm_connected=false" not in msg:
            msg = f"{msg} (real_vlm_connected=false)"
        kwargs.setdefault("code", "vlm_not_configured")
        kwargs.setdefault("retryable", False)
        kwargs.setdefault("details", {"provider": provider, "reason": reason, "real_vlm_connected": False})
        super().__init__(msg, **kwargs)


class VLMInvalidImageError(VLMError):
    """图片前置校验失败（MIME / 魔数 / 大小 / 空文件 / SVG·HTML 等），不发出任何请求。"""

    def __init__(self, message: str, *, rejection: str, **details: Any) -> None:
        det = {"rejection": rejection, **details}
        super().__init__(message, code="invalid_image", retryable=False, details=det)
        self.rejection = rejection


class VLMHTTPError(VLMError):
    """上游返回非 2xx（按 ``classify_http_status`` 分类，仅 429/408/5xx 可重试）。"""


class VLMTransportError(VLMError):
    """网络/超时等传输层异常（可重试）。"""


class VLMResponseError(VLMError):
    """HTTP 2xx 但响应信封/JSON 无法解析（不自动重试，避免空耗额度）。"""

    def __init__(self, message: str, **kwargs: Any) -> None:
        kwargs.setdefault("code", "response_invalid")
        kwargs.setdefault("retryable", False)
        super().__init__(message, **kwargs)


class VLMContentBlockedError(VLMError):
    """被厂商安全策略拦截（content_blocked，不重试）。"""

    def __init__(self, message: str, **kwargs: Any) -> None:
        kwargs.setdefault("code", "content_blocked")
        kwargs.setdefault("retryable", False)
        super().__init__(message, **kwargs)


def classify_http_status(status: int) -> tuple[str, bool]:
    """把 HTTP 状态码分类为 ``(code, retryable)``。"""
    if status in (401, 403):
        return "auth_error", False
    if status == 429:
        return "rate_limited", True
    if status == 408:
        return "timeout", True
    if 400 <= status < 500:
        return "client_error", False
    if 500 <= status < 600:
        return "server_error", True
    return "http_error", False


# ---------------------------------------------------------------------------
# Image validation / VLMImage
# ---------------------------------------------------------------------------
def sniff_image_magic(raw: bytes) -> str | None:
    """按文件头魔数识别允许的栅格图 MIME（PNG/JPEG/WebP）；无法识别返回 None。"""
    if raw.startswith(_PNG_MAGIC):
        return "image/png"
    if raw.startswith(_JPEG_MAGIC):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == _RIFF_TAG and raw[8:12] == _WEBP_TAG:
        return "image/webp"
    return None


def validate_vlm_image(
    raw: bytes | bytearray | memoryview,
    mime_type: str,
    *,
    max_image_bytes: int = MAX_IMAGE_BYTES,
) -> dict[str, Any]:
    """前置校验单张图片（声明 MIME + 真实魔数 + 大小），返回元数据摘要。

    绝不把图片字节或 base64 写进异常信息。拒绝 SVG/HTML/XML/脚本（含伪装扩展名）。
    """
    mime = str(mime_type or "").split(";")[0].strip().lower()
    if mime in REJECTED_IMAGE_MIME_TYPES:
        raise VLMInvalidImageError(
            f"media type {mime!r} is explicitly rejected (SVG/XML/HTML/script not allowed)",
            rejection="unsupported_media_type",
            mime_type=mime,
        )
    if mime not in ALLOWED_IMAGE_MIME_TYPES:
        raise VLMInvalidImageError(
            f"media type {mime!r} is not allowed; allowed: {', '.join(ALLOWED_IMAGE_MIME_TYPES)}",
            rejection="unsupported_media_type",
            mime_type=mime,
        )
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise VLMInvalidImageError(
            "image data must be bytes",
            rejection="invalid_image_data",
            mime_type=mime,
        )
    data = bytes(raw)
    if len(data) == 0:
        raise VLMInvalidImageError("image is empty (0 bytes)", rejection="empty_image", mime_type=mime)
    limit = max(1, min(int(max_image_bytes), MAX_IMAGE_BYTES))
    if len(data) > limit:
        raise VLMInvalidImageError(
            f"image is {len(data)} bytes; max allowed is {limit} bytes ({MAX_IMAGE_BYTES} bytes hard cap)",
            rejection="file_too_large",
            mime_type=mime,
            size_bytes=len(data),
            max_image_bytes=limit,
        )
    magic = sniff_image_magic(data)
    if magic is None:
        sniff = data[:1024].lower()
        if any(marker in sniff for marker in _XSS_MARKERS):
            raise VLMInvalidImageError(
                "SVG/XML/HTML/script content is rejected (magic number is not PNG/JPEG/WebP)",
                rejection="xss_content_rejected",
                mime_type=mime,
            )
        raise VLMInvalidImageError(
            "file header does not match any allowed raster image signature (PNG/JPEG/WebP); "
            "SVG/HTML/script and other formats are rejected",
            rejection="magic_mismatch",
            mime_type=mime,
        )
    if magic != mime:
        raise VLMInvalidImageError(
            f"declared mime_type {mime!r} does not match detected file magic {magic!r}",
            rejection="mime_magic_mismatch",
            mime_type=mime,
            detected_mime_type=magic,
        )
    return {
        "mime_type": mime,
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "magic_verified": True,
        "magic_signature": magic,
    }


@dataclass
class VLMImage:
    """一张待识别图片（内存字节 + 元数据）。

    构造时即前置校验：非法 MIME（SVG/HTML 等）、魔数不符、空文件、超过 10 MiB
    一律抛 ``VLMInvalidImageError``，不会产生任何网络请求。``repr`` 不含图片字节。
    """

    data: bytes = field(repr=False)
    mime_type: str = "image/png"
    image_id: str = "img_001"
    view_type: str = "dimensioned_photo"
    filename: str = ""
    size_bytes: int = field(init=False, default=0, repr=False)
    sha256: str = field(init=False, default="", repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.data, (bytes, bytearray, memoryview)):
            raise VLMInvalidImageError(
                "image data must be bytes", rejection="invalid_image_data", mime_type=str(self.mime_type)
            )
        self.data = bytes(self.data)
        meta = validate_vlm_image(self.data, self.mime_type, max_image_bytes=MAX_IMAGE_BYTES)
        self.mime_type = meta["mime_type"]
        self.size_bytes = meta["size_bytes"]
        self.sha256 = meta["sha256"]
        if not isinstance(self.image_id, str) or not self.image_id.strip():
            raise VLMInvalidImageError("image_id must be a non-empty string", rejection="invalid_metadata")
        self.image_id = self.image_id.strip()
        if len(self.image_id) > MAX_IMAGE_ID_CHARS:
            raise VLMInvalidImageError(
                f"image_id is too long (max {MAX_IMAGE_ID_CHARS} chars)", rejection="invalid_metadata"
            )
        if self.view_type not in ALLOWED_VIEW_TYPES:
            raise VLMInvalidImageError(
                f"view_type {self.view_type!r} is not allowed; allowed: {', '.join(ALLOWED_VIEW_TYPES)}",
                rejection="invalid_metadata",
            )
        name = str(self.filename or "").replace("\\", "/").split("/")[-1].strip()
        if "\x00" in name:
            raise VLMInvalidImageError("filename contains NUL byte", rejection="invalid_metadata")
        self.filename = name[:MAX_FILENAME_CHARS]

    @classmethod
    def from_base64(
        cls,
        image_base64: Any,
        mime_type: str,
        *,
        image_id: str = "img_001",
        view_type: str = "dimensioned_photo",
        filename: str = "",
    ) -> "VLMImage":
        """从标准 RFC 4648 base64（不带 ``data:`` 前缀）构造；超限在解码前即拒绝。"""
        if not isinstance(image_base64, str):
            raise VLMInvalidImageError("image_base64 must be a string", rejection="invalid_base64")
        s = image_base64.strip()
        if s.lower().startswith("data:"):
            raise VLMInvalidImageError(
                "data URL prefix is not accepted; send raw standard base64 in image_base64",
                rejection="invalid_base64",
            )
        if not s:
            raise VLMInvalidImageError("image_base64 is empty", rejection="empty_image")
        max_b64_chars = ((MAX_IMAGE_BYTES + 2) // 3) * 4 + 4
        if len(s) > max_b64_chars:
            raise VLMInvalidImageError(
                f"base64 payload is too large (max upload is {MAX_IMAGE_BYTES} bytes)",
                rejection="file_too_large",
                base64_chars=len(s),
                max_image_bytes=MAX_IMAGE_BYTES,
            )
        if any(ch.isspace() for ch in s):
            raise VLMInvalidImageError(
                "image_base64 must not contain whitespace or newlines", rejection="invalid_base64"
            )
        try:
            raw = base64.b64decode(s, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise VLMInvalidImageError(
                f"image_base64 is not valid standard base64: {exc}", rejection="invalid_base64"
            ) from None
        return cls(raw, mime_type, image_id=image_id, view_type=view_type, filename=filename)

    def to_base64(self) -> str:
        return base64.b64encode(self.data).decode("ascii")

    def to_data_uri(self) -> str:
        return f"data:{self.mime_type};base64,{self.to_base64()}"

    def metadata(self) -> dict[str, Any]:
        """可用于日志/响应的元数据（绝不含图片字节或 base64）。"""
        return {
            "image_id": self.image_id,
            "view_type": self.view_type,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def _env_float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _env_int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return default


@dataclass
class VLMConfig:
    """VLM 配置（``api_key`` 永不进入 repr / safe_dict / 日志）。

    环境变量（``VLMConfig.from_env``）：
      * ``AIS_VLM_PROVIDER``：``auto``（默认）| ``gemini`` | ``openai_compatible`` | ``none``
      * ``AIS_VLM_API_KEY``：通用 Key（优先）；Gemini 另读 ``GEMINI_API_KEY``；
        OpenAI-compatible 另读 ``AIS_VLM_OPENAI_API_KEY`` / ``OPENAI_API_KEY``。
        **不读取 ``MEGASEEK_API_KEY``**（MegaSeek 当前文档未见图片块，不作视觉后端）。
      * ``AIS_VLM_MODEL`` / ``AIS_VLM_BASE_URL`` / ``AIS_VLM_TIMEOUT_SECONDS`` /
        ``AIS_VLM_MAX_OUTPUT_TOKENS`` / ``AIS_VLM_MAX_RETRIES`` /
        ``AIS_VLM_TEMPERATURE`` / ``AIS_VLM_RETRY_BACKOFF_SECONDS`` /
        ``AIS_VLM_MAX_IMAGE_BYTES`` / ``AIS_VLM_USER_AGENT``
      * ``AIS_VLM_FALLBACK_MODELS``：逗号分隔的有序回退模型链（如
        ``gemini-flash-lite-latest,gemini-flash-latest``）；环境变量缺省时 Gemini 使用
        ``DEFAULT_GEMINI_FALLBACK_MODELS``（#205 实测经验），其他 provider 默认不回退；
        显式空串（``AIS_VLM_FALLBACK_MODELS=``）表示禁用回退。
    """

    provider: str = "auto"  # auto | gemini | openai_compatible | none
    model: str = ""
    fallback_models: tuple[str, ...] | None = None
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    max_retries: int = DEFAULT_MAX_RETRIES
    temperature: float = DEFAULT_TEMPERATURE
    retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS
    max_image_bytes: int = MAX_IMAGE_BYTES
    user_agent: str = DEFAULT_USER_AGENT

    def __post_init__(self) -> None:
        p = str(self.provider or "auto").strip().lower().replace("-", "_")
        aliases = {
            "": "auto",
            "auto": "auto",
            "gemini": "gemini",
            "google": "gemini",
            "openai": "openai_compatible",
            "openai_compat": "openai_compatible",
            "openai_compatible": "openai_compatible",
            "none": "none",
            "disabled": "none",
            "off": "none",
        }
        self.provider = aliases.get(p, "auto")
        self.model = str(self.model or "").strip()
        if self.fallback_models is not None:
            if isinstance(self.fallback_models, str):
                raw_items: Sequence[Any] = self.fallback_models.split(",")
            elif isinstance(self.fallback_models, (list, tuple)):
                raw_items = self.fallback_models
            else:
                raw_items = ()
            cleaned: list[str] = []
            for item in raw_items:
                name = str(item or "").strip()
                if name and name != self.model and name not in cleaned:
                    cleaned.append(name)
            self.fallback_models = tuple(cleaned[: max(0, MAX_MODEL_CHAIN_LENGTH - 1)])
        self.base_url = str(self.base_url or "").strip().rstrip("/")
        self.api_key = str(self.api_key or "").strip()
        try:
            self.timeout = float(self.timeout)
        except (TypeError, ValueError):
            self.timeout = DEFAULT_TIMEOUT_SECONDS
        if self.timeout <= 0:
            self.timeout = DEFAULT_TIMEOUT_SECONDS
        try:
            self.max_output_tokens = int(self.max_output_tokens)
        except (TypeError, ValueError):
            self.max_output_tokens = DEFAULT_MAX_OUTPUT_TOKENS
        if self.max_output_tokens <= 0:
            self.max_output_tokens = DEFAULT_MAX_OUTPUT_TOKENS
        try:
            self.max_retries = int(self.max_retries)
        except (TypeError, ValueError):
            self.max_retries = DEFAULT_MAX_RETRIES
        self.max_retries = max(0, min(MAX_RETRIES_HARD_CAP, self.max_retries))
        try:
            self.temperature = float(self.temperature)
        except (TypeError, ValueError):
            self.temperature = DEFAULT_TEMPERATURE
        try:
            self.retry_backoff_seconds = float(self.retry_backoff_seconds)
        except (TypeError, ValueError):
            self.retry_backoff_seconds = DEFAULT_RETRY_BACKOFF_SECONDS
        if self.retry_backoff_seconds < 0:
            self.retry_backoff_seconds = 0.0
        try:
            self.max_image_bytes = int(self.max_image_bytes)
        except (TypeError, ValueError):
            self.max_image_bytes = MAX_IMAGE_BYTES
        self.max_image_bytes = max(1, min(MAX_IMAGE_BYTES, self.max_image_bytes))
        self.user_agent = str(self.user_agent or DEFAULT_USER_AGENT).strip() or DEFAULT_USER_AGENT

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "VLMConfig":
        e = env if env is not None else os.environ
        requested = str(e.get("AIS_VLM_PROVIDER") or "auto").strip().lower().replace("-", "_")
        if requested in ("", "auto"):
            requested = "auto"
        elif requested in ("gemini", "google"):
            requested = "gemini"
        elif requested in ("openai", "openai_compat", "openai_compatible"):
            requested = "openai_compatible"
        elif requested in ("none", "disabled", "off"):
            requested = "none"
        else:
            requested = "auto"

        # 只读取下面这些明确列出的键；绝不读取 MEGASEEK_API_KEY。
        generic_key = str(e.get("AIS_VLM_API_KEY") or "").strip()
        gemini_key = generic_key or str(e.get("GEMINI_API_KEY") or "").strip()
        openai_key = (
            generic_key
            or str(e.get("AIS_VLM_OPENAI_API_KEY") or "").strip()
            or str(e.get("OPENAI_API_KEY") or "").strip()
        )

        resolved = requested
        if requested == "auto":
            if gemini_key:
                resolved = "gemini"  # 免费线优先
            elif openai_key:
                resolved = "openai_compatible"
            else:
                resolved = "none"

        api_key = ""
        if resolved == "gemini":
            api_key = gemini_key
        elif resolved == "openai_compatible":
            api_key = openai_key

        model_env = str(e.get("AIS_VLM_MODEL") or "").strip()
        base_env = str(e.get("AIS_VLM_BASE_URL") or "").strip().rstrip("/")
        if resolved == "gemini":
            model = model_env or DEFAULT_GEMINI_MODEL
            base_url = base_env or DEFAULT_GEMINI_BASE_URL
        elif resolved == "openai_compatible":
            model = model_env or DEFAULT_OPENAI_MODEL
            base_url = base_env or DEFAULT_OPENAI_BASE_URL
        else:
            model = model_env
            base_url = base_env

        fallback_models: tuple[str, ...] | None
        if "AIS_VLM_FALLBACK_MODELS" in e:
            raw_fb = str(e.get("AIS_VLM_FALLBACK_MODELS") or "")
            fallback_models = tuple(part.strip() for part in raw_fb.split(",") if part.strip())
        else:
            fallback_models = None  # 未显式配置：Gemini 在 model_chain 中用 #205 默认链

        return cls(
            provider=resolved,
            model=model,
            fallback_models=fallback_models,
            base_url=base_url,
            api_key=api_key,
            timeout=_env_float(e, "AIS_VLM_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS),
            max_output_tokens=_env_int(e, "AIS_VLM_MAX_OUTPUT_TOKENS", DEFAULT_MAX_OUTPUT_TOKENS),
            max_retries=_env_int(e, "AIS_VLM_MAX_RETRIES", DEFAULT_MAX_RETRIES),
            temperature=_env_float(e, "AIS_VLM_TEMPERATURE", DEFAULT_TEMPERATURE),
            retry_backoff_seconds=_env_float(
                e, "AIS_VLM_RETRY_BACKOFF_SECONDS", DEFAULT_RETRY_BACKOFF_SECONDS
            ),
            max_image_bytes=_env_int(e, "AIS_VLM_MAX_IMAGE_BYTES", MAX_IMAGE_BYTES),
            user_agent=str(e.get("AIS_VLM_USER_AGENT") or DEFAULT_USER_AGENT).strip() or DEFAULT_USER_AGENT,
        )

    @property
    def key_configured(self) -> bool:
        return bool(self.api_key)

    @property
    def real_vlm_connected(self) -> bool:
        return bool(self.api_key and self.model and self.provider in ("gemini", "openai_compatible"))

    @property
    def resolved_fallback_models(self) -> tuple[str, ...]:
        """生效的回退模型：未显式配置时 Gemini 用 #205 实测默认链，其他 provider 为空。"""
        if self.fallback_models is not None:
            return tuple(self.fallback_models)
        if self.provider == "gemini":
            return tuple(DEFAULT_GEMINI_FALLBACK_MODELS)
        return ()

    @property
    def model_chain(self) -> tuple[str, ...]:
        """有序模型回退链：``model`` 在链首，随后是去重保序的 fallback，最长 MAX_MODEL_CHAIN_LENGTH。"""
        chain: list[str] = []
        if self.model:
            chain.append(self.model)
        for name in self.resolved_fallback_models:
            clean = str(name or "").strip()
            if clean and clean not in chain:
                chain.append(clean)
        return tuple(chain[:MAX_MODEL_CHAIN_LENGTH])

    def safe_dict(self) -> dict[str, Any]:
        """安全配置摘要（绝不含 API Key）。"""
        return {
            "provider": self.provider,
            "model": self.model,
            "fallback_models": list(self.resolved_fallback_models),
            "model_chain": list(self.model_chain),
            "base_url": self.base_url,
            "key_configured": self.key_configured,
            "real_vlm_connected": self.real_vlm_connected,
            "timeout": self.timeout,
            "max_output_tokens": self.max_output_tokens,
            "max_retries": self.max_retries,
            "temperature": self.temperature,
            "retry_backoff_seconds": self.retry_backoff_seconds,
            "max_image_bytes": self.max_image_bytes,
            "user_agent": self.user_agent,
            "prompt_version": VLM_PROMPT_VERSION,
            "contract_version": VLM_CONTRACT_VERSION,
        }


# ---------------------------------------------------------------------------
# Output contract check（PartSpec v2 + evidence/confidence + v2_compat gate）
# ---------------------------------------------------------------------------
def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass
class VLMOutputCheck:
    """VLM 输出的结构化校验结果（合同层 + v2_compat 门禁）。"""

    spec: dict[str, Any] | None
    ok: bool
    status: str  # ready_to_downgrade | needs_clarification | invalid_output
    blocks_codegen: bool
    contract_violations: list[str] = field(default_factory=list)
    normalizations: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    validation: V2ValidationResult | None = None
    downgrade: DowngradeResult | None = None
    clarification_questions: list[ClarificationQuestion] = field(default_factory=list)
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD

    @property
    def needs_clarification(self) -> bool:
        return bool(self.validation is not None and self.validation.needs_clarification)

    @property
    def warnings(self) -> list[str]:
        return list(self.validation.warnings) if self.validation is not None else []

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "blocks_codegen": self.blocks_codegen,
            "confidence_threshold": self.confidence_threshold,
            "contract_violations": list(self.contract_violations),
            "normalizations": list(self.normalizations),
            "errors": list(self.errors),
            "warnings": self.warnings,
            "gate_issues": list(self.validation.gate_issues) if self.validation is not None else [],
            "low_confidence_items": (
                list(self.validation.low_confidence_items) if self.validation is not None else []
            ),
            "needs_clarification": self.needs_clarification,
            "clarification_questions": [q.to_dict() for q in self.clarification_questions],
            "downgrade_status": self.downgrade.status if self.downgrade is not None else None,
            "downgrade_ok": bool(self.downgrade.ok) if self.downgrade is not None else False,
            "v1_spec_present": bool(
                self.downgrade is not None and self.downgrade.v1_spec is not None
            ),
        }


def _normalize_vlm_spec(
    raw_spec: Any,
    *,
    expected_image_ids: Sequence[str] | None = None,
) -> tuple[dict[str, Any] | None, list[str], list[str]]:
    """规范化模型输出并收集合同违规（不判 schema 语义错误，交给 v2_compat）。"""
    violations: list[str] = []
    normalizations: list[str] = []
    if not isinstance(raw_spec, dict):
        return None, ["output: VLM output must be a JSON object (PartSpec v2.0)"], []

    spec = copy.deepcopy(raw_spec)

    # 顶层默认值（不是猜尺寸，只是补安全的结构默认）
    if "schema_version" not in spec:
        spec["schema_version"] = "2.0"
        normalizations.append("schema_version: missing -> '2.0'")
    elif spec.get("schema_version") != "2.0":
        violations.append(f"schema_version: must be '2.0', got {spec.get('schema_version')!r}")

    if "input_mode" not in spec or spec.get("input_mode") in (None, ""):
        spec["input_mode"] = "image"
        normalizations.append("input_mode: missing -> 'image'")
    elif spec.get("input_mode") not in ("image", "text_and_image"):
        violations.append(
            f"input_mode: VLM output must be 'image' or 'text_and_image', got {spec.get('input_mode')!r}"
        )

    if "part_type" not in spec or spec.get("part_type") in (None, ""):
        spec["part_type"] = "custom"
        normalizations.append("part_type: missing -> 'custom'")
    if "constraints" not in spec:
        spec["constraints"] = []
        normalizations.append("constraints: missing -> []")
    if "assumptions" not in spec:
        spec["assumptions"] = []
        normalizations.append("assumptions: missing -> []")
    if "open_questions" not in spec:
        spec["open_questions"] = []
        normalizations.append("open_questions: missing -> []")

    # evidence 必须存在且非空；evidence[].image_id 必须来自实际输入图片
    evidence = spec.get("evidence")
    ev_ids: set[str] = set()
    expected_ids = set(expected_image_ids) if expected_image_ids is not None else None
    if not isinstance(evidence, list) or len(evidence) == 0:
        violations.append("evidence: VLM output must include a non-empty evidence[] list")
    else:
        for i, ev in enumerate(evidence):
            if not isinstance(ev, dict) or not isinstance(ev.get("id"), str) or not ev["id"]:
                violations.append(
                    f"evidence[{i}]: evidence item must be an object with a non-empty string id"
                )
                continue
            eid = ev["id"]
            if eid in ev_ids:
                violations.append(f"evidence[{i}]: duplicate evidence id {eid!r}")
            ev_ids.add(eid)
            img_ref = ev.get("image_id")
            if expected_ids is not None and img_ref not in expected_ids:
                violations.append(
                    f"evidence[{eid}].image_id: {img_ref!r} does not match any supplied image_id "
                    f"{sorted(expected_ids)!r}"
                )

    def _check_estimate_meta(kind: str, ident: Any, item: dict[str, Any]) -> None:
        conf = item.get("confidence")
        if not _is_number(conf):
            violations.append(
                f"{kind}[{ident}].confidence: missing or non-numeric (required for source='image_estimate')"
            )
        elif not (0.0 <= float(conf) <= 1.0):
            violations.append(f"{kind}[{ident}].confidence: {conf!r} outside [0, 1]")
        ref = item.get("evidence_ref")
        if not isinstance(ref, str) or not ref:
            violations.append(
                f"{kind}[{ident}].evidence_ref: missing (required for source='image_estimate')"
            )
        elif ev_ids and ref not in ev_ids:
            violations.append(
                f"{kind}[{ident}].evidence_ref: {ref!r} does not resolve to any evidence[].id"
            )

    # parameters[]：VLM 输出一律 image_estimate（禁止冒充 user / ai_default）
    params = spec.get("parameters")
    if not isinstance(params, list) or len(params) == 0:
        violations.append("parameters: VLM output must include a non-empty parameters[] list")
    else:
        for p in params:
            if not isinstance(p, dict):
                continue  # schema 校验会报结构错误
            name = p.get("name", "<unnamed>")
            src = p.get("source")
            if src != "image_estimate":
                if "source" not in p:
                    p["source"] = "image_estimate"
                    normalizations.append(f"parameters[{name}].source: missing -> 'image_estimate'")
                else:
                    violations.append(
                        f"parameters[{name}].source: VLM output must use source='image_estimate' "
                        f"(got {src!r}); a vision model cannot claim user/ai_default values"
                    )
                    p["source"] = "image_estimate"
                    normalizations.append(f"parameters[{name}].source: {src!r} -> 'image_estimate'")
            if p.get("confirmed") is not False:
                old = p.get("confirmed")
                p["confirmed"] = False
                normalizations.append(
                    f"parameters[{name}].confirmed: {old!r} -> false (only the user can confirm)"
                )
            if p.get("estimated") is not True:
                old = p.get("estimated")
                p["estimated"] = True
                normalizations.append(f"parameters[{name}].estimated: {old!r} -> true (image_estimate)")
            _check_estimate_meta("parameters", name, p)

    # constraints[]：image_estimate（必须有 confidence/evidence_ref）或 ai_default（工程默认）
    constraints = spec.get("constraints")
    if isinstance(constraints, list):
        for c in constraints:
            if not isinstance(c, dict):
                continue
            cid = c.get("id", "<unnamed>")
            src = c.get("source")
            if src is None:
                src = "image_estimate"
                c["source"] = src
                normalizations.append(f"constraints[{cid}].source: missing -> 'image_estimate'")
            if src == "user":
                violations.append(
                    f"constraints[{cid}].source: VLM output must not claim source='user'"
                )
                c["source"] = "image_estimate"
                src = "image_estimate"
                normalizations.append(f"constraints[{cid}].source: 'user' -> 'image_estimate'")
            elif src not in ("image_estimate", "ai_default"):
                violations.append(
                    f"constraints[{cid}].source: must be 'image_estimate' or 'ai_default', got {src!r}"
                )
            if c.get("confirmed") is not False:
                old = c.get("confirmed")
                c["confirmed"] = False
                normalizations.append(
                    f"constraints[{cid}].confirmed: {old!r} -> false (only the user can confirm)"
                )
            if src == "image_estimate":
                if c.get("estimated") is not True:
                    old = c.get("estimated")
                    c["estimated"] = True
                    normalizations.append(
                        f"constraints[{cid}].estimated: {old!r} -> true (image_estimate)"
                    )
                _check_estimate_meta("constraints", cid, c)

    # assumptions[]：模型不得冒充 user
    assumptions = spec.get("assumptions")
    if isinstance(assumptions, list):
        for a in assumptions:
            if isinstance(a, dict) and a.get("source") == "user":
                violations.append(
                    f"assumptions[{a.get('id', '<unnamed>')}].source: VLM output must not claim source='user'"
                )
                a["source"] = "image_estimate"
                normalizations.append(
                    f"assumptions[{a.get('id', '<unnamed>')}].source: 'user' -> 'image_estimate'"
                )

    return spec, violations, normalizations


def check_vlm_output(
    raw_spec: Any,
    *,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    expected_image_ids: Sequence[str] | None = None,
) -> VLMOutputCheck:
    """校验 VLM 输出（合同层 + PartSpec v2 校验 + 低置信门禁），纯函数、不联网。

    - 合同违规或 v2 结构/语义错误 → ``status="invalid_output"``、``blocks_codegen=True``；
    - 合规但存在未确认 critical 估算或低置信 critical 项 → ``status="needs_clarification"``、
      ``blocks_codegen=True``，``downgrade.v1_spec is None``（绝不硬猜尺寸）；
    - 只有全部关键项已确认（或全为次要项）才可能 ``status="ready_to_downgrade"``。
    """
    spec, violations, normalizations = _normalize_vlm_spec(
        raw_spec, expected_image_ids=expected_image_ids
    )
    if spec is None:
        return VLMOutputCheck(
            spec=None,
            ok=False,
            status="invalid_output",
            blocks_codegen=True,
            contract_violations=list(violations),
            normalizations=list(normalizations),
            errors=list(violations),
            validation=None,
            downgrade=None,
            clarification_questions=[],
            confidence_threshold=float(confidence_threshold),
        )

    validation = validate_v2_spec(spec, confidence_threshold=confidence_threshold)
    downgrade = downgrade_v2_to_v1(spec, confidence_threshold=confidence_threshold)
    errors = list(validation.errors)
    ok = (not violations) and (not errors)

    if not ok:
        status = "invalid_output"
        blocks_codegen = True
        questions = list(validation.clarification_questions)
    elif validation.needs_clarification or validation.blocks_codegen:
        status = "needs_clarification"
        blocks_codegen = True
        questions = list(validation.clarification_questions)
    else:
        status = "ready_to_downgrade"
        blocks_codegen = False
        questions = []

    return VLMOutputCheck(
        spec=spec,
        ok=ok,
        status=status,
        blocks_codegen=blocks_codegen,
        contract_violations=list(violations),
        normalizations=list(normalizations),
        errors=errors,
        validation=validation,
        downgrade=downgrade,
        clarification_questions=questions,
        confidence_threshold=float(confidence_threshold),
    )


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------
@dataclass
class VLMResult:
    """一次 VLM 识别调用的统一结果（厂商无关）。"""

    provider: str
    model: str
    real_vlm_connected: bool
    status: str  # ready_to_downgrade | needs_clarification | invalid_output
    blocks_codegen: bool
    spec: dict[str, Any] | None
    output_check: VLMOutputCheck
    model_used: str = ""
    model_attempted_chain: list[str] = field(default_factory=list)
    model_failures: list[dict[str, Any]] = field(default_factory=list)
    raw_text: str = field(default="", repr=False)
    json_repair_attempts: int = 0
    repairs_applied: list[str] = field(default_factory=list)
    attempts: int = 1
    usage: dict[str, Any] = field(default_factory=dict)
    redacted_headers: dict[str, str] = field(default_factory=dict)
    finish_reason: str | None = None
    prompt_version: str = VLM_PROMPT_VERSION

    @property
    def needs_clarification(self) -> bool:
        return self.status == "needs_clarification"

    @property
    def clarification_questions(self) -> list[ClarificationQuestion]:
        return list(self.output_check.clarification_questions)

    @property
    def downgrade(self) -> DowngradeResult | None:
        return self.output_check.downgrade

    @property
    def v1_spec(self) -> dict[str, Any] | None:
        dg = self.output_check.downgrade
        return dg.v1_spec if dg is not None else None

    @property
    def evidence(self) -> list[dict[str, Any]]:
        if isinstance(self.spec, dict) and isinstance(self.spec.get("evidence"), list):
            return list(self.spec["evidence"])
        return []

    def to_dict(self) -> dict[str, Any]:
        """安全摘要（不含 API Key、图片字节/base64、raw_text）。"""
        return {
            "provider": self.provider,
            "model": self.model,
            "model_used": self.model_used or self.model,
            "model_attempted_chain": list(self.model_attempted_chain) or [self.model],
            "model_failures": [dict(f) for f in self.model_failures],
            "real_vlm_connected": self.real_vlm_connected,
            "status": self.status,
            "blocks_codegen": self.blocks_codegen,
            "needs_clarification": self.needs_clarification,
            "attempts": self.attempts,
            "json_repair_attempts": self.json_repair_attempts,
            "repairs_applied": list(self.repairs_applied),
            "usage": dict(self.usage),
            "redacted_headers": dict(self.redacted_headers),
            "finish_reason": self.finish_reason,
            "prompt_version": self.prompt_version,
            "raw_text_chars": len(self.raw_text or ""),
            "output_check": self.output_check.to_dict(),
        }


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------
VLMTransport = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, str]]


def _default_transport(
    url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - configured endpoint
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
        return int(exc.code), body
    except TimeoutError:
        raise VLMTransportError("VLM transport timeout", code="timeout", retryable=True) from None
    except Exception as exc:  # urllib errors do not carry request headers; caller redacts anyway
        raise VLMTransportError(
            f"VLM transport error: {type(exc).__name__}: {exc}", code="network_error", retryable=True
        ) from None


# ---------------------------------------------------------------------------
# Provider protocol
# ---------------------------------------------------------------------------
@runtime_checkable
class VLMProvider(Protocol):
    """厂商无关的 VLM 协议（结构化鸭子类型）。"""

    provider_name: str
    real_vlm_connected: bool
    call_count: int

    def describe(self) -> dict[str, Any]:
        """返回安全状态摘要（provider/model/real_vlm_connected/...，绝不含 Key）。"""
        ...

    def recognize(
        self,
        images: "VLMImage | Sequence[VLMImage]",
        *,
        text: str = "",
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ) -> VLMResult:
        ...


# ---------------------------------------------------------------------------
# Base client（共享校验 / 重试 / 脱敏 / 输出门禁）
# ---------------------------------------------------------------------------
class _BaseVLMClient:
    provider_name = "base"

    def __init__(
        self,
        config: VLMConfig,
        *,
        transport: VLMTransport | None = None,
        secrets: Iterable[str] = (),
        logger: logging.Logger | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.config = config
        self._transport: VLMTransport = transport or _default_transport
        self.logger = logger or logging.getLogger(LOGGER_NAME)
        self._secrets = [s for s in [config.api_key, *list(secrets)] if s]
        self._filter = install_redacting_filter(self.logger, self._secrets)
        self._sleep: Callable[[float], None] = sleep_fn or time.sleep
        self.call_count = 0

    # -- status -------------------------------------------------------------
    @property
    def real_vlm_connected(self) -> bool:
        return bool(self.config.api_key and self.config.model)

    def describe(self) -> dict[str, Any]:
        d = self.config.safe_dict()
        d["provider"] = self.provider_name
        d["real_vlm_connected"] = self.real_vlm_connected
        d["status"] = "configured" if self.real_vlm_connected else "not_configured"
        return d

    # -- redaction ----------------------------------------------------------
    def _redact(self, value: Any) -> str:
        return redact_text(value, self._secrets)

    def _redact_body(self, body: Any, images: Sequence[VLMImage]) -> str:
        snippet = self._redact(str(body or "")[:300])
        for img in images:
            try:
                b64 = img.to_base64()
            except Exception:
                continue
            if b64 and b64 in snippet:
                snippet = snippet.replace(b64, "[IMAGE_REDACTED]")
        return snippet

    # -- request helpers ----------------------------------------------------
    def _validate_ready(self) -> None:
        if not self.config.api_key or not self.config.model:
            raise VLMNotConfiguredError(
                provider=self.provider_name,
                reason="api_key or model is missing",
            )

    def _coerce_images(self, images: "VLMImage | Sequence[VLMImage]") -> list[VLMImage]:
        if isinstance(images, VLMImage):
            imgs = [images]
        elif isinstance(images, Sequence) and not isinstance(images, (str, bytes, bytearray)):
            imgs = list(images)
        else:
            raise VLMInvalidImageError(
                "images must be a VLMImage or a sequence of VLMImage", rejection="invalid_image_object"
            )
        if not imgs:
            raise VLMInvalidImageError("at least one image is required", rejection="no_images")
        for img in imgs:
            if not isinstance(img, VLMImage):
                raise VLMInvalidImageError(
                    "images must contain VLMImage instances", rejection="invalid_image_object"
                )
            if img.size_bytes > self.config.max_image_bytes:
                raise VLMInvalidImageError(
                    f"image {img.image_id} is {img.size_bytes} bytes; max allowed is "
                    f"{self.config.max_image_bytes} bytes",
                    rejection="file_too_large",
                    size_bytes=img.size_bytes,
                    max_image_bytes=self.config.max_image_bytes,
                )
        return imgs

    def _backoff(self, attempt: int) -> None:
        delay = self.config.retry_backoff_seconds * (2 ** (attempt - 1))
        if delay > 0:
            self._sleep(delay)

    def _request_with_retry(
        self,
        imgs: Sequence[VLMImage],
        user_text: str,
        *,
        max_output_tokens: int | None,
        temperature: float | None,
    ) -> tuple[int, str, int, str, list[str], list[dict[str, Any]]]:
        """按模型回退链顺序发请求。

        返回 ``(status, body, attempts, model_used, attempted_chain, failures)``。

        尝试预算：``max_attempts = 1 + config.max_retries``（默认 3，硬上限 4，配置更大
        也会在 ``VLMConfig`` 里被钳制到 ``MAX_RETRIES_HARD_CAP``）。第 k 次尝试使用
        ``chain[min(k-1, len(chain)-1)]``：
          * 遇到可重试瞬态错误（503/429/408/5xx/超时/网络抖动）→ 立即换链中下一个模型；
          * 链已耗尽 → 重试链尾模型（指数退避）；
          * 非瞬态错误（400/401/403 等、非重试传输错误）→ 立即终止，不跨模型掩盖；
          * 200 但信封/JSON 不可解析、安全拦截、合同违规 → 在 ``recognize`` 后段按原策略
            处理，不触发模型回退。

        每个失败模型都记录脱敏后的 ``{model, attempt, status, code, retryable}``，
        绝不记录响应正文、API Key 或图片 base64。
        """
        chain = self.config.model_chain or (self.config.model,)
        max_attempts = 1 + self.config.max_retries
        attempted: list[str] = []
        failures: list[dict[str, Any]] = []
        timeout = self.config.timeout
        err: VLMError | None = None
        for attempt in range(1, max_attempts + 1):
            model = chain[min(attempt - 1, len(chain) - 1)]
            url = self._endpoint_url(model)
            headers = self._headers()
            payload = self._build_payload(
                imgs,
                user_text,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
                model=model,
            )
            redacted = redact_headers(headers)
            if model not in attempted:
                attempted.append(model)
            self.logger.info(
                "vlm_request provider=%s model=%s url=%s headers=%s images=%d image_bytes=%d "
                "image_sha256=%s text_chars=%d attempt=%d/%d",
                self.provider_name,
                model,
                url,
                redacted,
                len(imgs),
                sum(i.size_bytes for i in imgs),
                [i.sha256[:12] for i in imgs],
                len(user_text),
                attempt,
                max_attempts,
            )
            self.call_count += 1
            try:
                status, body = self._transport(url, headers, payload, timeout)
            except VLMError as exc:
                err = VLMTransportError(
                    self._redact(str(exc)),
                    code=exc.code or "network_error",
                    retryable=bool(exc.retryable),
                    status=getattr(exc, "status", None),
                )
            except Exception as exc:
                msg = self._redact(f"{type(exc).__name__}: {exc}")
                err = VLMTransportError(
                    f"VLM transport error: {msg}", code="network_error", retryable=True
                )
            else:
                status = int(status)
                body = body or ""
                if 200 <= status < 300:
                    return status, body, attempt, model, attempted, failures
                code, retryable = classify_http_status(status)
                snippet = self._redact_body(body, imgs)
                err = VLMHTTPError(
                    f"VLM HTTP {status} ({code}): {snippet}",
                    code=code,
                    retryable=retryable,
                    status=status,
                )

            failures.append(
                {
                    "model": model,
                    "attempt": attempt,
                    "status": err.status,
                    "code": err.code,
                    "retryable": bool(err.retryable),
                }
            )
            if not err.retryable:
                # 非瞬态错误（401/403/400/非重试传输错误）：立即终止，绝不跨模型掩盖。
                break
            if attempt >= max_attempts:
                break
            next_model = chain[min(attempt, len(chain) - 1)]
            if next_model != model:
                self.logger.warning(
                    "vlm_model_fallback from=%s to=%s status=%s code=%s attempt=%d/%d",
                    model,
                    next_model,
                    err.status,
                    err.code,
                    attempt,
                    max_attempts,
                )
            elif err.code in ("timeout", "network_error"):
                self.logger.warning(
                    "vlm_transport_retry attempt=%d/%d model=%s code=%s",
                    attempt,
                    max_attempts,
                    model,
                    err.code,
                )
            else:
                self.logger.warning(
                    "vlm_http_retry attempt=%d/%d model=%s status=%s code=%s",
                    attempt,
                    max_attempts,
                    model,
                    err.status,
                    err.code,
                )
            self._backoff(attempt)

        if err is None:  # pragma: no cover - max_attempts >= 1 always yields an error here
            raise VLMError("VLM request failed without a response")
        # 诚实报错：错误里带上去重脱敏的尝试链与每个失败模型的错误码/状态码（无正文）。
        if len(attempted) > 1 or len(failures) > 1:
            failure_summary = ", ".join(
                f"{f['model']}={f['status'] if f['status'] is not None else f['code']}({f['code']})"
                for f in failures
            )
            err.args = (
                f"{err} (model_attempted_chain={list(attempted)}; failures: {failure_summary})",
            )
        err.details.update(
            {
                "model_attempted_chain": list(attempted),
                "model_failures": [dict(f) for f in failures],
                "model_used": None,
                "attempts": len(failures),
            }
        )
        raise err

    # -- provider hooks -----------------------------------------------------
    def _headers(self) -> dict[str, str]:  # pragma: no cover - overridden
        raise NotImplementedError

    def _endpoint_url(self, model: str | None = None) -> str:  # pragma: no cover - overridden
        raise NotImplementedError

    def _build_payload(
        self,
        images: Sequence[VLMImage],
        text: str,
        *,
        max_output_tokens: int | None,
        temperature: float | None,
        model: str | None = None,
    ) -> dict[str, Any]:  # pragma: no cover - overridden
        raise NotImplementedError

    def _parse_envelope(self, body: str) -> tuple[str, dict[str, Any], str | None]:  # pragma: no cover
        raise NotImplementedError

    # -- main API -----------------------------------------------------------
    def recognize(
        self,
        images: "VLMImage | Sequence[VLMImage]",
        *,
        text: str = "",
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ) -> VLMResult:
        self._validate_ready()
        imgs = self._coerce_images(images)
        user_text = str(text or "").strip()
        if len(user_text) > MAX_USER_TEXT_CHARS:
            user_text = user_text[:MAX_USER_TEXT_CHARS]

        headers = self._headers()
        redacted = redact_headers(headers)

        status, body, attempts, model_used, attempted_chain, failures = self._request_with_retry(
            imgs,
            user_text,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
        )
        failure_summary = [
            f"{f['model']}={f['status'] if f['status'] is not None else f['code']}({f['code']})"
            for f in failures
        ]
        self.logger.info(
            "vlm_response status=%s bytes=%d attempts=%d model_used=%s "
            "model_attempted_chain=%s model_failures=%s",
            status,
            len(body),
            attempts,
            model_used,
            attempted_chain,
            failure_summary,
        )
        raw_text, usage, finish_reason = self._parse_envelope(body)
        if not raw_text.strip():
            raise VLMResponseError("VLM response contained no text content")

        try:
            value, repair_attempts, repairs = parse_json_strict(raw_text)
        except JSONParseError as exc:
            msg = self._redact(str(exc))
            self.logger.warning(
                "vlm_json parse_ok=false model=%s json_repair_attempts=%d repairs=%s error=%s",
                model_used,
                exc.json_repair_attempts,
                exc.repairs,
                msg,
            )
            raise VLMResponseError(
                f"VLM response is not valid JSON even after {exc.json_repair_attempts} repair(s): {msg}",
                details={
                    "json_repair_attempts": exc.json_repair_attempts,
                    "repairs": list(exc.repairs),
                    "model_used": model_used,
                    "model_attempted_chain": list(attempted_chain),
                },
            ) from None

        check = check_vlm_output(
            value,
            confidence_threshold=confidence_threshold,
            expected_image_ids=[img.image_id for img in imgs],
        )
        self.logger.info(
            "vlm_contract status=%s blocks_codegen=%s violations=%d errors=%d "
            "questions=%d json_repair_attempts=%d model_used=%s",
            check.status,
            check.blocks_codegen,
            len(check.contract_violations),
            len(check.errors),
            len(check.clarification_questions),
            repair_attempts,
            model_used,
        )
        return VLMResult(
            provider=self.provider_name,
            model=model_used,
            model_used=model_used,
            model_attempted_chain=list(attempted_chain),
            model_failures=[dict(f) for f in failures],
            real_vlm_connected=self.real_vlm_connected,
            status=check.status,
            blocks_codegen=check.blocks_codegen,
            spec=check.spec,
            output_check=check,
            raw_text=raw_text,
            json_repair_attempts=repair_attempts,
            repairs_applied=list(repairs),
            attempts=attempts,
            usage=dict(usage or {}),
            redacted_headers=redacted,
            finish_reason=finish_reason,
            prompt_version=VLM_PROMPT_VERSION,
        )


# ---------------------------------------------------------------------------
# Gemini adapter（free tier first；native inlineData）
# ---------------------------------------------------------------------------
class GeminiVLMClient(_BaseVLMClient):
    """Gemini ``generateContent`` 适配器：原生 ``inlineData`` base64 图片块。"""

    provider_name = "gemini"

    def _endpoint_url(self, model: str | None = None) -> str:
        m = str(model or self.config.model).strip()
        if m.startswith("models/"):
            m = m[len("models/") :]
        base = (self.config.base_url or DEFAULT_GEMINI_BASE_URL).rstrip("/")
        return f"{base}/models/{m}:generateContent"

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.config.user_agent or DEFAULT_USER_AGENT,
            # Key 走请求头，绝不放进 URL（避免被访问日志记录）。
            "x-goog-api-key": self.config.api_key,
        }

    def _build_payload(
        self,
        images: Sequence[VLMImage],
        text: str,
        *,
        max_output_tokens: int | None,
        temperature: float | None,
        model: str | None = None,
    ) -> dict[str, Any]:
        parts: list[dict[str, Any]] = []
        for img in images:
            parts.append({"text": f"image_id={img.image_id} view_type={img.view_type}"})
            parts.append(
                {"inlineData": {"mimeType": img.mime_type, "data": img.to_base64()}}
            )
        if text:
            parts.append(
                {"text": f"用户补充文字（仅作参考，数值仍须有图片证据与置信度）：{text}"}
            )
        parts.append({"text": "请只输出一个 PartSpec v2.0 JSON 对象。"})
        max_tokens = self.config.max_output_tokens if max_output_tokens is None else int(max_output_tokens)
        return {
            "systemInstruction": {"parts": [{"text": VLM_SYSTEM_INSTRUCTION}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": self.config.temperature if temperature is None else float(temperature),
                "maxOutputTokens": max_tokens,
                "responseMimeType": "application/json",
            },
        }

    def _parse_envelope(self, body: str) -> tuple[str, dict[str, Any], str | None]:
        try:
            env = json.loads(body)
        except Exception as exc:
            raise VLMResponseError(
                f"VLM response envelope is not JSON: {self._redact(str(exc))}"
            ) from None
        if not isinstance(env, dict):
            raise VLMResponseError("VLM response envelope must be a JSON object")
        fb = env.get("promptFeedback")
        if isinstance(fb, dict) and fb.get("blockReason"):
            raise VLMContentBlockedError(
                f"VLM request blocked by provider safety filter: blockReason={fb.get('blockReason')}",
                details={"block_reason": str(fb.get("blockReason"))},
            )
        candidates = env.get("candidates")
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            raise VLMResponseError("VLM response missing candidates[0]")
        cand = candidates[0]
        finish = cand.get("finishReason")
        if finish in _BLOCKED_GEMINI_FINISH_REASONS:
            raise VLMContentBlockedError(
                f"VLM response blocked by provider safety filter (finishReason={finish})",
                details={"finish_reason": str(finish)},
            )
        content = cand.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        pieces: list[str] = []
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    pieces.append(part["text"])
        usage = env.get("usageMetadata")
        return "".join(pieces), (usage if isinstance(usage, dict) else {}), (
            str(finish) if finish is not None else None
        )


# ---------------------------------------------------------------------------
# OpenAI-compatible adapter（image_url data URI fallback）
# ---------------------------------------------------------------------------
class OpenAICompatVLMClient(_BaseVLMClient):
    """OpenAI-compatible ``/chat/completions`` 适配器：``image_url`` data URI。"""

    provider_name = "openai_compatible"

    def _endpoint_url(self, model: str | None = None) -> str:
        base = (self.config.base_url or DEFAULT_OPENAI_BASE_URL).rstrip("/")
        return f"{base}/chat/completions"

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.config.user_agent or DEFAULT_USER_AGENT,
            "Authorization": f"Bearer {self.config.api_key}",
        }

    def _build_payload(
        self,
        images: Sequence[VLMImage],
        text: str,
        *,
        max_output_tokens: int | None,
        temperature: float | None,
        model: str | None = None,
    ) -> dict[str, Any]:
        content: list[dict[str, Any]] = []
        for img in images:
            content.append({"type": "text", "text": f"image_id={img.image_id} view_type={img.view_type}"})
            content.append({"type": "image_url", "image_url": {"url": img.to_data_uri()}})
        if text:
            content.append(
                {"type": "text", "text": f"用户补充文字（仅作参考，数值仍须有图片证据与置信度）：{text}"}
            )
        content.append({"type": "text", "text": "请只输出一个 PartSpec v2.0 JSON 对象。"})
        max_tokens = self.config.max_output_tokens if max_output_tokens is None else int(max_output_tokens)
        return {
            "model": model or self.config.model,
            "messages": [
                {"role": "system", "content": VLM_SYSTEM_INSTRUCTION},
                {"role": "user", "content": content},
            ],
            "temperature": self.config.temperature if temperature is None else float(temperature),
            "max_tokens": max_tokens,
        }

    def _parse_envelope(self, body: str) -> tuple[str, dict[str, Any], str | None]:
        try:
            env = json.loads(body)
        except Exception as exc:
            raise VLMResponseError(
                f"VLM response envelope is not JSON: {self._redact(str(exc))}"
            ) from None
        if not isinstance(env, dict):
            raise VLMResponseError("VLM response envelope must be a JSON object")
        choices = env.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise VLMResponseError("VLM response missing choices[0]")
        choice = choices[0]
        msg = choice.get("message")
        finish = choice.get("finish_reason")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            pieces = [
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ]
            text = "".join(pieces)
        else:
            text = ""
        refusal = msg.get("refusal") if isinstance(msg, dict) else None
        if not text and (finish == "content_filter" or refusal):
            raise VLMContentBlockedError(
                f"VLM response blocked by provider safety filter (finish_reason={finish!r})",
                details={"finish_reason": str(finish), "refusal": bool(refusal)},
            )
        usage = env.get("usage")
        return text, (usage if isinstance(usage, dict) else {}), (
            str(finish) if finish is not None else None
        )


# ---------------------------------------------------------------------------
# Unavailable client（无 Key 诚实状态）
# ---------------------------------------------------------------------------
class UnavailableVLMClient:
    """未配置任何 VLM 凭据时的显式占位（``real_vlm_connected=False``，绝不假装连通）。

    - ``describe()`` 明示 ``real_vlm_connected: False`` 与原因；
    - ``recognize()`` 直接抛 ``VLMNotConfiguredError``（消息含 ``real_vlm_connected=false``），
      **零网络请求**。
    """

    provider_name = "none"
    real_vlm_connected = False

    def __init__(self, config: VLMConfig | None = None, *, reason: str | None = None) -> None:
        self.config = config or VLMConfig(provider="none")
        self.provider = "none"
        self.call_count = 0
        self.reason = reason or (
            "no VLM API key configured; set GEMINI_API_KEY (Gemini free tier, preferred) "
            "or AIS_VLM_PROVIDER=openai_compatible with AIS_VLM_API_KEY"
        )

    def describe(self) -> dict[str, Any]:
        return {
            "provider": "none",
            "requested_provider": self.config.provider,
            "model": self.config.model,
            "fallback_models": list(self.config.resolved_fallback_models),
            "model_chain": list(self.config.model_chain),
            "base_url": self.config.base_url,
            "real_vlm_connected": False,
            "key_configured": False,
            "status": "not_configured",
            "reason": self.reason,
            "prompt_version": VLM_PROMPT_VERSION,
            "contract_version": VLM_CONTRACT_VERSION,
        }

    def recognize(
        self,
        images: "VLMImage | Sequence[VLMImage] | None" = None,
        *,
        text: str = "",
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ) -> VLMResult:
        raise VLMNotConfiguredError(
            "VLM provider is not configured (no API key); real_vlm_connected=false; "
            "no request was sent. " + self.reason,
            provider=self.config.provider,
            reason=self.reason,
        )


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------
def build_vlm_client(
    *,
    config: VLMConfig | None = None,
    env: Mapping[str, str] | None = None,
    transport: VLMTransport | None = None,
    secrets: Iterable[str] = (),
    logger: logging.Logger | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> VLMProvider:
    """按配置/环境变量构建 VLM 客户端；无 Key 时返回 ``UnavailableVLMClient``。

    选择顺序（``AIS_VLM_PROVIDER`` 未指定或为 ``auto`` 时）：Gemini 免费线优先
    （有 ``GEMINI_API_KEY``/``AIS_VLM_API_KEY``）→ OpenAI-compatible 备用 →
    都没有则显式未连通（``real_vlm_connected=False``）。**不读取 ``MEGASEEK_API_KEY``**。
    """
    cfg = config if config is not None else VLMConfig.from_env(env)
    if cfg.provider == "auto":
        if cfg.api_key:
            cfg = replace(
                cfg,
                provider="gemini"
                if (not cfg.base_url or "googleapis.com" in cfg.base_url)
                else "openai_compatible",
            )
    if cfg.provider == "gemini":
        if not cfg.api_key or not cfg.model:
            return UnavailableVLMClient(
                cfg,
                reason=(
                    "Gemini provider selected but GEMINI_API_KEY (or AIS_VLM_API_KEY) "
                    "or model is missing"
                ),
            )
        if not cfg.base_url:
            cfg = replace(cfg, base_url=DEFAULT_GEMINI_BASE_URL)
        return GeminiVLMClient(
            cfg, transport=transport, secrets=secrets, logger=logger, sleep_fn=sleep_fn
        )
    if cfg.provider == "openai_compatible":
        if not cfg.api_key or not cfg.model:
            return UnavailableVLMClient(
                cfg,
                reason=(
                    "OpenAI-compatible provider selected but AIS_VLM_API_KEY "
                    "(or AIS_VLM_OPENAI_API_KEY/OPENAI_API_KEY) or model is missing"
                ),
            )
        if not cfg.base_url:
            cfg = replace(cfg, base_url=DEFAULT_OPENAI_BASE_URL)
        return OpenAICompatVLMClient(
            cfg, transport=transport, secrets=secrets, logger=logger, sleep_fn=sleep_fn
        )
    if cfg.provider == "none":
        return UnavailableVLMClient(
            cfg,
            reason=(
                "no VLM API key configured; set GEMINI_API_KEY (Gemini free tier, preferred) "
                "or AIS_VLM_PROVIDER=openai_compatible with AIS_VLM_API_KEY"
            ),
        )
    return UnavailableVLMClient(cfg, reason=f"unsupported VLM provider {cfg.provider!r}")
