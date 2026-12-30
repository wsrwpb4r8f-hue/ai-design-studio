"""Dual-brain LLM contract layer: strict JSON + counted repairs + redacted logs."""

from ais.llm.client import (
    LLMClient,
    LLMConfig,
    LLMConfigError,
    LLMError,
    LLMJsonContractError,
    LLMJsonResult,
    LLMResponse,
    LlmContractRecord,
)
from ais.llm.json_extract import JSONParseError, parse_json_strict
from ais.llm.prompts import (
    BUILD123D_CHEATSHEET,
    CLARIFY_AND_SPEC_PROMPT,
    GENERATE_SCRIPT_PROMPT,
    PROMPTS,
    PROMPT_VERSION,
    REPAIR_PROMPT,
    build_clarify_messages,
    build_codegen_messages,
    build_repair_messages,
    prompt_hashes,
)
from ais.llm.redact import (
    RedactingFilter,
    collect_secrets,
    install_redacting_filter,
    redact_headers,
    redact_text,
    sha256_prefix,
)

__all__ = [
    "BUILD123D_CHEATSHEET",
    "CLARIFY_AND_SPEC_PROMPT",
    "GENERATE_SCRIPT_PROMPT",
    "JSONParseError",
    "LLMClient",
    "LLMConfig",
    "LLMConfigError",
    "LLMError",
    "LLMJsonContractError",
    "LLMJsonResult",
    "LLMResponse",
    "LlmContractRecord",
    "PROMPTS",
    "PROMPT_VERSION",
    "REPAIR_PROMPT",
    "RedactingFilter",
    "build_clarify_messages",
    "build_codegen_messages",
    "build_repair_messages",
    "collect_secrets",
    "install_redacting_filter",
    "parse_json_strict",
    "prompt_hashes",
    "redact_headers",
    "redact_text",
    "sha256_prefix",
]
