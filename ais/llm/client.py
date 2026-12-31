"""Provider-agnostic LLMClient — dual brain (cloud / local) for Phase 1.

Both brains speak the OpenAI-compatible ``/chat/completions`` protocol:

  cloud : any hosted OpenAI-compatible endpoint (AIS_LLM_MODE=cloud)
  local : Ollama / vLLM / LM Studio / llama.cpp server (AIS_LLM_MODE=local,
          default base URL http://127.0.0.1:11434/v1, API key optional)
  mock  : unit tests only (AIS_LLM_PROVIDER=mock) — NEVER used for benchmarks

Contract guarantees:
  * API key comes from local ``.env`` / environment only; it is never logged,
    never included in LlmContractRecord, and never passed to the sandbox.
  * Request headers are logged ONLY as ``name -> sha256:<8 hex>``.
  * ``generate_json`` uses strict JSON with deterministic repair and exposes
    ``json_repair_attempts`` on every record (never hidden).
"""

from __future__ import annotations

import json
import logging
import os
import random
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from ais.engines.base import LLM_ERROR
from ais.llm.json_extract import JSONParseError, parse_json_strict
from ais.llm.redact import (
    collect_secrets,
    install_redacting_filter,
    redact_headers,
    redact_text,
    sha256_prefix,
)

LOGGER_NAME = "ais.llm"

# Some hosted gateways reject Python urllib's default User-Agent with HTTP 403.
# A normal explicit UA is sent on every request (overridable via AIS_LLM_USER_AGENT).
DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; AIDesignStudio/0.1)"

# ---------------------------------------------------------------------------
# Transient HTTP/transport retry policy (ROI #1)
# ---------------------------------------------------------------------------
# Hard cap on configurable retries (total attempts = 1 + max_retries).
MAX_RETRIES_HARD_CAP = 4
# A single backoff wait is never longer than this many seconds.
MAX_BACKOFF_SECONDS = 8.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_BACKOFF_SECONDS = 1.0

# HTTP statuses that are safe to retry (transient upstream conditions).
RETRYABLE_HTTP_STATUS: frozenset[int] = frozenset(
    {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
)

Transport = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, str]]


def is_retryable_status(status: int | None) -> bool:
    return status is not None and int(status) in RETRYABLE_HTTP_STATUS


def classify_http_status(status: int | None) -> str:
    """Map an HTTP status to a normalized, secret-free error code."""
    if status is None:
        return "network_error"
    s = int(status)
    if s == 429:
        return "rate_limited"
    if s == 408:
        return "timeout"
    if s in (401, 403):
        return "auth_error"
    if 200 <= s < 300:
        return "client_error"  # malformed 2xx envelope / missing choices
    if s >= 500 or s == 425:
        return "server_error"
    return "client_error"


def _is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):  # socket.timeout is an alias of TimeoutError (py>=3.10)
        return True
    if "timeout" in type(exc).__name__.lower():
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, BaseException):
        return _is_timeout_exception(reason)
    if isinstance(reason, str) and "timed out" in reason.lower():
        return True
    return "timed out" in str(exc).lower()


class LLMError(RuntimeError):
    def __init__(
        self,
        message: str,
        code: str = LLM_ERROR,
        status: int | None = None,
        *,
        retryable: bool = False,
        attempts: int = 1,
        attempt_log: tuple[dict[str, Any], ...] = (),
    ):
        super().__init__(message)
        self.code = code
        self.status = status
        self.retryable = bool(retryable)
        self.attempts = int(attempts)
        self.attempt_log: tuple[dict[str, Any], ...] = tuple(attempt_log)


class LLMConfigError(LLMError):
    pass


class LLMJsonContractError(LLMError):
    """Raised when a response cannot be used as strict JSON.

    Two cases share this retryable-by-contract error:
      * the assistant message has no usable text at all (``content`` is null,
        missing, blank or not a string) — F1.1; or
      * the text cannot be parsed as JSON even after counted deterministic repairs.

    The record (and the exception) carries compact, secret-free metadata so the
    caller can build a targeted retry hint without storing raw tool arguments or
    the full body: ``finish_reason``, ``has_tool_calls`` and ``empty_content``.
    """

    def __init__(
        self,
        message: str,
        record: "LlmContractRecord",
        *,
        finish_reason: str | None = None,
        has_tool_calls: bool = False,
        raw_text: str | None = None,
        empty_content: bool = False,
    ):
        super().__init__(message)
        self.record = record
        self.finish_reason = finish_reason if finish_reason is not None else getattr(record, "finish_reason", None)
        self.has_tool_calls = bool(has_tool_calls or getattr(record, "has_tool_calls", False))
        self.raw_text = raw_text
        self.empty_content = bool(empty_content)


@dataclass
class LLMConfig:
    mode: str = "cloud"  # "cloud" | "local"
    provider: str = "openai-compatible"  # "openai-compatible" | "mock"
    base_url: str = "https://api.openai.com/v1"
    model: str = ""
    api_key: str = field(default="", repr=False)
    temperature: float = 0.0
    # NOTE: reasoning models (e.g. deepseek-v4.1-flash) count hidden reasoning
    # tokens against max_tokens; the 2048 default can be consumed entirely by
    # reasoning (finish_reason=length, empty content). For reasoning models set
    # AIS_LLM_MAX_OUTPUT_TOKENS >= 8192 (16384 recommended; the MegaSeek
    # benchmark run used 16384).
    max_output_tokens: int = 2048
    timeout: float = 90.0
    user_agent: str = DEFAULT_USER_AGENT
    # transient HTTP/transport retries: total attempts = 1 + max_retries (hard cap 4)
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS

    def __post_init__(self) -> None:
        try:
            n = int(self.max_retries)
        except (TypeError, ValueError):
            n = DEFAULT_MAX_RETRIES
        self.max_retries = max(0, min(MAX_RETRIES_HARD_CAP, n))
        try:
            b = float(self.retry_backoff_seconds)
        except (TypeError, ValueError):
            b = DEFAULT_RETRY_BACKOFF_SECONDS
        self.retry_backoff_seconds = max(0.0, b)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "LLMConfig":
        e = env if env is not None else os.environ
        provider = (e.get("AIS_LLM_PROVIDER") or "openai-compatible").strip().lower()
        mode = (e.get("AIS_LLM_MODE") or ("local" if provider == "local" else "cloud")).strip().lower()
        base_url = (e.get("AIS_LLM_BASE_URL") or "").strip()
        if not base_url:
            base_url = "http://127.0.0.1:11434/v1" if mode == "local" else "https://api.openai.com/v1"
        return cls(
            mode=mode,
            provider="mock" if provider == "mock" else "openai-compatible",
            base_url=base_url.rstrip("/"),
            model=(e.get("AIS_LLM_MODEL") or "").strip(),
            api_key=(e.get("AIS_LLM_API_KEY") or "").strip(),
            temperature=float(e.get("AIS_LLM_TEMPERATURE", 0.0) or 0.0),
            # 推理模型的隐藏 reasoning token 计入 max_tokens：需 >= 8192（建议 16384），见字段注释
            max_output_tokens=int(e.get("AIS_LLM_MAX_OUTPUT_TOKENS", 2048) or 2048),
            timeout=float(e.get("AIS_LLM_TIMEOUT_SECONDS", 90.0) or 90.0),
            user_agent=(e.get("AIS_LLM_USER_AGENT") or DEFAULT_USER_AGENT).strip(),
            max_retries=_parse_int_env(e.get("AIS_LLM_MAX_RETRIES"), DEFAULT_MAX_RETRIES),
            retry_backoff_seconds=_parse_float_env(
                e.get("AIS_LLM_RETRY_BACKOFF_SECONDS"), DEFAULT_RETRY_BACKOFF_SECONDS
            ),
        )

    @property
    def key_configured(self) -> bool:
        return bool(self.api_key)

    def safe_dict(self) -> dict[str, Any]:
        """Config summary with no secret material."""
        return {
            "mode": self.mode,
            "provider": self.provider,
            "base_url": self.base_url,
            "model": self.model,
            "key_configured": self.key_configured,
            "temperature": self.temperature,
            "max_output_tokens": self.max_output_tokens,
            "timeout": self.timeout,
            "user_agent": self.user_agent,
            "max_retries": self.max_retries,
            "retry_backoff_seconds": self.retry_backoff_seconds,
        }


@dataclass
class LLMResponse:
    text: str
    model: str
    usage: dict[str, Any] = field(default_factory=dict)
    finish_reason: str | None = None
    # compact trace only: whether the assistant message carried tool_calls
    # (raw tool arguments are never stored)
    has_tool_calls: bool = False
    redacted_headers: dict[str, str] = field(default_factory=dict)
    mode: str = "cloud"
    provider: str = "openai-compatible"
    # number of actual HTTP requests this response took (1 + transient retries)
    attempts: int = 1
    attempt_log: tuple[dict[str, Any], ...] = ()


@dataclass
class LlmContractRecord:
    json_repair_attempts: int
    parse_ok: bool
    repairs_applied: list[str] = field(default_factory=list)
    redacted_headers: dict[str, str] = field(default_factory=dict)
    mode: str = "cloud"
    provider: str = "openai-compatible"
    model: str = ""
    transport_attempts: int = 1
    # compact trace fields (F1.1): finish reason + whether the message had tool_calls
    finish_reason: str | None = None
    has_tool_calls: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LLMJsonResult:
    value: Any
    record: LlmContractRecord
    response: LLMResponse


def _parse_int_env(raw: Any, default: int) -> int:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _parse_float_env(raw: Any, default: float) -> float:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _normalize_finish_reason(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)[:64]


def _message_has_tool_calls(message: dict[str, Any]) -> bool:
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, (list, tuple, dict)):
        return len(tool_calls) > 0
    return bool(tool_calls)


def _content_issue(content_present: bool, content: Any) -> str:
    """Classify an unusable message.content without echoing its value."""
    if not content_present:
        return "missing_content"
    if content is None:
        return "content_null"
    if not isinstance(content, str):
        return f"content_non_string:{type(content).__name__}"
    return "content_blank"


def _default_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - user-configured endpoint
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
        return int(exc.code), body
    except Exception as exc:
        # urllib exceptions do not include request headers, but redact defensively anyway.
        # Transport failures are transient by default and retried by LLMClient.chat().
        code = "timeout" if _is_timeout_exception(exc) else "network_error"
        raise LLMError(
            f"LLM transport error: {type(exc).__name__}: {redact_text(str(exc))}",
            code=code,
            status=None,
            retryable=True,
        ) from None


class LLMClient:
    def __init__(
        self,
        config: LLMConfig,
        *,
        transport: Transport | None = None,
        secrets: list[str] | None = None,
        logger: logging.Logger | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        jitter_fn: Callable[[], float] | None = None,
    ):
        self.config = config
        self._transport = transport or _default_transport
        self.logger = logger or logging.getLogger(LOGGER_NAME)
        self._secrets = list(secrets or []) + collect_secrets()
        if config.api_key:
            self._secrets.append(config.api_key)
        self._filter = install_redacting_filter(self.logger, self._secrets)
        self._sleep_fn = sleep_fn or time.sleep
        self._jitter_fn = jitter_fn or random.random
        self.call_count = 0  # actual HTTP requests sent (every retry attempt included)
        self.transport_retry_attempts = 0  # retries actually issued after a transient failure

    # -- helpers -----------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.config.user_agent or DEFAULT_USER_AGENT,
        }
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        return headers

    def _validate_config(self) -> None:
        if self.config.provider == "mock":
            return
        if not self.config.model:
            raise LLMConfigError("AIS_LLM_MODEL is not configured")
        if self.config.mode == "cloud" and not self.config.api_key:
            raise LLMConfigError("cloud mode requires AIS_LLM_API_KEY (API key is not configured)")

    def _log_request(self, url: str, headers: dict[str, str], payload: dict[str, Any]) -> None:
        redacted = redact_headers(headers)
        self.logger.info(
            "llm_request mode=%s provider=%s url=%s model=%s headers=%s messages=%d",
            self.config.mode,
            self.config.provider,
            url,
            payload.get("model", ""),
            redacted,
            len(payload.get("messages", [])),
        )

    def _backoff_delay(self, failed_attempt: int) -> float:
        """Exponential backoff with multiplicative jitter, capped at MAX_BACKOFF_SECONDS."""
        base = max(0.0, float(self.config.retry_backoff_seconds)) * (2 ** max(0, int(failed_attempt) - 1))
        try:
            j = float(self._jitter_fn())
        except Exception:  # pragma: no cover - defensive
            j = 1.0
        j = max(0.0, min(1.0, j))
        factor = 0.5 + 0.5 * j  # jitter in [0.5, 1.0]
        return min(MAX_BACKOFF_SECONDS, base * factor)

    # -- chat --------------------------------------------------------------
    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        attempt_guard: Callable[[], None] | None = None,
    ) -> LLMResponse:
        """POST /chat/completions with bounded transient retries.

        A transient failure (HTTP 408/425/429/5xx-retryable/520-524 or a transport
        timeout/connection reset) is retried up to ``config.max_retries`` times with
        exponential backoff + jitter (single wait capped at 8.0s). Non-retryable
        HTTP statuses (400/401/403/404/405/413/422 ...) and malformed 2xx envelopes
        stop immediately after 1 request.

        ``attempt_guard`` is invoked once for every actual HTTP request (the initial
        attempt and each retry; for a retry it runs before the backoff wait, so a
        refused retry neither sleeps nor sends) so callers can enforce a hard LLM-call
        budget; if it raises, no request is sent. Failed attempts are recorded in
        ``LLMError.attempt_log`` (secret-free) and each retry logs ``llm_retry
        attempt=k/n status=... code=... wait=...s``. ``self.call_count`` counts actual
        HTTP requests sent (every retry attempt included).
        """
        if not isinstance(messages, list) or not messages:
            raise LLMError("messages must be a non-empty list", code="client_error", retryable=False)
        self._validate_config()
        headers = self._headers()
        payload = {
            "model": self.config.model or "mock",
            "messages": messages,
            "temperature": self.config.temperature if temperature is None else temperature,
            "max_tokens": self.config.max_output_tokens if max_tokens is None else max_tokens,
        }
        url = f"{self.config.base_url}/chat/completions" if self.config.provider != "mock" else "mock://chat/completions"
        redacted = redact_headers(headers)
        self._log_request(url, headers, payload)

        max_attempts = 1 + max(0, int(self.config.max_retries))
        attempt_log: list[dict[str, Any]] = []

        for attempt in range(1, max_attempts + 1):
            if attempt == 1 and attempt_guard is not None:
                attempt_guard()
            self.call_count += 1
            status: int | None
            err_code: str
            retryable: bool
            message: str
            try:
                status, body = self._transport(url, headers, payload, self.config.timeout)
            except LLMError as exc:
                # Transport already raised a classified error (e.g. _default_transport).
                status = exc.status
                if status is not None:
                    err_code = exc.code if exc.code != LLM_ERROR else classify_http_status(status)
                    retryable = bool(getattr(exc, "retryable", False)) or is_retryable_status(status)
                else:
                    err_code = exc.code if exc.code != LLM_ERROR else "network_error"
                    retryable = bool(getattr(exc, "retryable", True))
                message = redact_text(str(exc), self._secrets)
            except Exception as exc:  # noqa: BLE001 - classified below, never leaked raw
                status = None
                err_code = "timeout" if _is_timeout_exception(exc) else "network_error"
                retryable = True
                message = redact_text(f"LLM transport error: {type(exc).__name__}: {exc}", self._secrets)
            else:
                self.logger.info("llm_response status=%s bytes=%d", status, len(body or ""))
                if 200 <= status < 300:
                    try:
                        envelope = json.loads(body)
                    except Exception as exc:
                        msg = f"LLM response envelope is not JSON: {redact_text(str(exc), self._secrets)}"
                        attempt_log.append(
                            {
                                "attempt": attempt,
                                "status": int(status),
                                "code": "client_error",
                                "retryable": False,
                                "wait_s": None,
                                "message": msg[:200],
                            }
                        )
                        raise LLMError(
                            msg,
                            code="client_error",
                            status=int(status),
                            retryable=False,
                            attempts=attempt,
                            attempt_log=tuple(attempt_log),
                        ) from None
                    try:
                        choice = envelope["choices"][0]
                    except Exception:
                        msg = "LLM response missing choices[0]"
                        attempt_log.append(
                            {
                                "attempt": attempt,
                                "status": int(status),
                                "code": "client_error",
                                "retryable": False,
                                "wait_s": None,
                                "message": msg,
                            }
                        )
                        raise LLMError(
                            msg,
                            code="client_error",
                            status=int(status),
                            retryable=False,
                            attempts=attempt,
                            attempt_log=tuple(attempt_log),
                        ) from None
                    message = choice.get("message") if isinstance(choice, dict) else None
                    if not isinstance(message, dict):
                        msg = "LLM response missing choices[0].message"
                        attempt_log.append(
                            {
                                "attempt": attempt,
                                "status": int(status),
                                "code": "client_error",
                                "retryable": False,
                                "wait_s": None,
                                "message": msg,
                            }
                        )
                        raise LLMError(
                            msg,
                            code="client_error",
                            status=int(status),
                            retryable=False,
                            attempts=attempt,
                            attempt_log=tuple(attempt_log),
                        ) from None
                    finish_reason = _normalize_finish_reason(choice.get("finish_reason"))
                    has_tool_calls = _message_has_tool_calls(message)
                    content_present = "content" in message
                    content = message.get("content")
                    # F1.1: null / missing / blank / non-string content is NEVER
                    # json.dumps()'d into "null" and is NEVER a non-retryable
                    # client_error — it is a retryable strict-JSON contract failure.
                    if not isinstance(content, str) or not content.strip():
                        issue = _content_issue(content_present, content)
                        model_name = str(envelope.get("model", self.config.model) or "")
                        record = LlmContractRecord(
                            json_repair_attempts=0,
                            parse_ok=False,
                            repairs_applied=[],
                            redacted_headers=redacted,
                            mode=self.config.mode,
                            provider=self.config.provider,
                            model=model_name,
                            transport_attempts=attempt,
                            finish_reason=finish_reason,
                            has_tool_calls=has_tool_calls,
                        )
                        msg = (
                            f"LLM response has no usable JSON text ({issue}; "
                            f"finish_reason={finish_reason or 'none'}; "
                            f"has_tool_calls={'true' if has_tool_calls else 'false'})"
                        )
                        self.logger.warning(
                            "llm_json parse_ok=false model=%s reason=%s finish_reason=%s has_tool_calls=%s",
                            model_name,
                            issue,
                            finish_reason or "none",
                            has_tool_calls,
                        )
                        raise LLMJsonContractError(
                            redact_text(msg, self._secrets),
                            record,
                            finish_reason=finish_reason,
                            has_tool_calls=has_tool_calls,
                            empty_content=True,
                        ) from None
                    return LLMResponse(
                        text=content,
                        model=envelope.get("model", self.config.model),
                        usage=envelope.get("usage", {}) or {},
                        finish_reason=finish_reason,
                        has_tool_calls=has_tool_calls,
                        redacted_headers=redacted,
                        mode=self.config.mode,
                        provider=self.config.provider,
                        attempts=attempt,
                        attempt_log=tuple(attempt_log),
                    )
                err_code = classify_http_status(status)
                retryable = is_retryable_status(status)
                message = f"LLM HTTP {status}: {redact_text((body or '')[:300], self._secrets)}"

            entry: dict[str, Any] = {
                "attempt": attempt,
                "status": status,
                "code": err_code,
                "retryable": retryable,
                "wait_s": None,
                "message": message[:200],
            }
            if retryable and attempt < max_attempts:
                # Reserve the budget for the NEXT HTTP request BEFORE sleeping: if the
                # guard refuses, LLMBudgetExceeded is raised with no sleep and no request.
                if attempt_guard is not None:
                    attempt_guard()
                wait = self._backoff_delay(attempt)
                entry["wait_s"] = round(wait, 3)
                attempt_log.append(entry)
                self.logger.warning(
                    "llm_retry attempt=%d/%d status=%s code=%s wait=%.3fs",
                    attempt,
                    max_attempts,
                    status if status is not None else "none",
                    err_code,
                    wait,
                )
                self._sleep_fn(wait)
                self.transport_retry_attempts += 1
                continue
            attempt_log.append(entry)
            raise LLMError(
                message,
                code=err_code,
                status=status,
                retryable=retryable,
                attempts=attempt,
                attempt_log=tuple(attempt_log),
            ) from None
        # pragma: no cover - loop always returns or raises
        raise LLMError("LLM request failed", code="network_error", retryable=True)

    # -- strict JSON -------------------------------------------------------
    def generate_json(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        attempt_guard: Callable[[], None] | None = None,
    ) -> LLMJsonResult:
        resp = self.chat(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            attempt_guard=attempt_guard,
        )
        try:
            value, attempts, repairs = parse_json_strict(resp.text)
            record = LlmContractRecord(
                json_repair_attempts=attempts,
                parse_ok=True,
                repairs_applied=repairs,
                redacted_headers=resp.redacted_headers,
                mode=resp.mode,
                provider=resp.provider,
                model=resp.model,
                transport_attempts=resp.attempts,
                finish_reason=resp.finish_reason,
                has_tool_calls=resp.has_tool_calls,
            )
            self.logger.info(
                "llm_json parse_ok=true model=%s json_repair_attempts=%d repairs=%s finish_reason=%s has_tool_calls=%s",
                resp.model,
                attempts,
                repairs,
                resp.finish_reason or "none",
                resp.has_tool_calls,
            )
            return LLMJsonResult(value=value, record=record, response=resp)
        except JSONParseError as exc:
            record = LlmContractRecord(
                json_repair_attempts=exc.json_repair_attempts,
                parse_ok=False,
                repairs_applied=list(exc.repairs),
                redacted_headers=resp.redacted_headers,
                mode=resp.mode,
                provider=resp.provider,
                model=resp.model,
                transport_attempts=resp.attempts,
                finish_reason=resp.finish_reason,
                has_tool_calls=resp.has_tool_calls,
            )
            self.logger.warning(
                "llm_json parse_ok=false model=%s json_repair_attempts=%d finish_reason=%s has_tool_calls=%s error=%s",
                resp.model,
                exc.json_repair_attempts,
                resp.finish_reason or "none",
                resp.has_tool_calls,
                redact_text(str(exc), self._secrets),
            )
            raise LLMJsonContractError(
                redact_text(str(exc), self._secrets),
                record,
                finish_reason=resp.finish_reason,
                has_tool_calls=resp.has_tool_calls,
                raw_text=redact_text(resp.text, self._secrets),
                empty_content=False,
            ) from None


__all__ = [
    "LLMClient",
    "LLMConfig",
    "LLMConfigError",
    "LLMError",
    "LLMJsonContractError",
    "LLMJsonResult",
    "LLMResponse",
    "LlmContractRecord",
    "MAX_BACKOFF_SECONDS",
    "MAX_RETRIES_HARD_CAP",
    "RETRYABLE_HTTP_STATUS",
    "classify_http_status",
    "is_retryable_status",
    "sha256_prefix",
]
