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

Transport = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, str]]


class LLMError(RuntimeError):
    def __init__(self, message: str, code: str = LLM_ERROR, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


class LLMConfigError(LLMError):
    pass


class LLMJsonContractError(LLMError):
    """Raised when a response cannot be parsed as JSON even after counted repairs."""

    def __init__(self, message: str, record: "LlmContractRecord"):
        super().__init__(message)
        self.record = record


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
        }


@dataclass
class LLMResponse:
    text: str
    model: str
    usage: dict[str, Any] = field(default_factory=dict)
    finish_reason: str | None = None
    redacted_headers: dict[str, str] = field(default_factory=dict)
    mode: str = "cloud"
    provider: str = "openai-compatible"


@dataclass
class LlmContractRecord:
    json_repair_attempts: int
    parse_ok: bool
    repairs_applied: list[str] = field(default_factory=list)
    redacted_headers: dict[str, str] = field(default_factory=dict)
    mode: str = "cloud"
    provider: str = "openai-compatible"
    model: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LLMJsonResult:
    value: Any
    record: LlmContractRecord
    response: LLMResponse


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
        raise LLMError(f"LLM transport error: {type(exc).__name__}: {redact_text(str(exc))}") from None


class LLMClient:
    def __init__(
        self,
        config: LLMConfig,
        *,
        transport: Transport | None = None,
        secrets: list[str] | None = None,
        logger: logging.Logger | None = None,
    ):
        self.config = config
        self._transport = transport or _default_transport
        self.logger = logger or logging.getLogger(LOGGER_NAME)
        self._secrets = list(secrets or []) + collect_secrets()
        if config.api_key:
            self._secrets.append(config.api_key)
        self._filter = install_redacting_filter(self.logger, self._secrets)
        self.call_count = 0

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

    # -- chat --------------------------------------------------------------
    def chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        if not isinstance(messages, list) or not messages:
            raise LLMError("messages must be a non-empty list")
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
        self.call_count += 1
        status, body = self._transport(url, headers, payload, self.config.timeout)
        self.logger.info("llm_response status=%s bytes=%d", status, len(body or ""))
        if status < 200 or status >= 300:
            raise LLMError(
                f"LLM HTTP {status}: {redact_text((body or '')[:300], self._secrets)}",
                status=status,
            )
        try:
            envelope = json.loads(body)
        except Exception as exc:
            raise LLMError(f"LLM response envelope is not JSON: {redact_text(str(exc), self._secrets)}") from None
        try:
            choice = envelope["choices"][0]
            text = choice["message"]["content"]
            finish_reason = choice.get("finish_reason")
        except Exception:
            raise LLMError("LLM response missing choices[0].message.content") from None
        return LLMResponse(
            text=text if isinstance(text, str) else json.dumps(text),
            model=envelope.get("model", self.config.model),
            usage=envelope.get("usage", {}) or {},
            finish_reason=finish_reason,
            redacted_headers=redacted,
            mode=self.config.mode,
            provider=self.config.provider,
        )

    # -- strict JSON -------------------------------------------------------
    def generate_json(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMJsonResult:
        resp = self.chat(messages, temperature=temperature, max_tokens=max_tokens)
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
            )
            self.logger.info(
                "llm_json parse_ok=true model=%s json_repair_attempts=%d repairs=%s",
                resp.model,
                attempts,
                repairs,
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
            )
            self.logger.warning(
                "llm_json parse_ok=false model=%s json_repair_attempts=%d error=%s",
                resp.model,
                exc.json_repair_attempts,
                redact_text(str(exc), self._secrets),
            )
            raise LLMJsonContractError(redact_text(str(exc), self._secrets), record) from None


__all__ = [
    "LLMClient",
    "LLMConfig",
    "LLMConfigError",
    "LLMError",
    "LLMJsonContractError",
    "LLMJsonResult",
    "LLMResponse",
    "LlmContractRecord",
    "sha256_prefix",
]
