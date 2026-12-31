"""M3 单 Agent 闭环状态机（docs/ARCHITECTURE.md §3.3、§6.1–6.2）。

    IDLE → CLARIFYING（缺关键尺寸/未确认 critical ai_default → ≤3 个带建议值追问）
         → SPEC_READY（PartSpec 结构 + S1–S12 语义双通过且 blocks_codegen=false）
         → GENERATED（CodeGen LLM）
         → EXECUTED（沙箱）
         → CHECKED（B-rep 测量 + 硬编码 C1–C5）
         → PREVIEW_READY（全部硬门禁通过；warning 不阻塞）
         → REPAIRING → GENERATED ……（最多 MAX_REPAIR=3 轮；每轮写 repair_log.json）
         → NEEDS_HUMAN（3 轮后仍失败；保留上一可用版本，绝不静默重试/放宽断言）

硬约束：
  * ``MAX_REPAIR = 3``、``MAX_LLM_CALLS = 8``（每个请求；3 类调用点：Clarify/Spec 1、
    CodeGen 1、Repair ≤3、严格 JSON 解析/瞬时错误重试余量 3）。
  * 语义校验未通过或 ``blocks_codegen=true`` 时**绝不调用 CodeGen LLM**（Spec-First 门禁）。
  * 每轮修复把 ``failed[]``（只含硬门禁失败项）与 ≤20 行 ``traceback_excerpt`` 传给
    Repair Prompt；不传宿主敏感信息（Key / 环境变量）。
  * 版本存储：``versions/v{n}/`` 完整落盘 ``spec.json, script.py, part.step,
    part.stl, measure.json, check.json, repair_log.json, version_meta.json``；
    失败尝试也保留（``advance_current=False``），上一可用版本永不覆盖。

注意：测试使用 MockLLM（``AIS_LLM_PROVIDER=mock``）只验证管线；不是真实 LLM 基准分。
"""

from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Callable

from ais.engines.base import LLM_BUDGET_EXCEEDED
from ais.llm.client import LLMClient, LLMConfigError, LLMError, LLMJsonContractError, LLMJsonResult
from ais.llm.prompts import (
    PROMPT_VERSION,
    build_clarify_messages,
    build_codegen_messages,
    build_contract_repair_messages,
    build_repair_messages,
    prompt_hashes,
    sanitize_failed,
    traceback_excerpt,
)
from ais.llm.redact import redact_text
from ais.pipeline.parametric import PartRunResult, recompute_with_edits, run_part
from ais.sandbox.build123d_lint import lint_build123d_015
from ais.spec import SpecEditError, SpecValidationError, confirm_parameter, validate_spec
from ais.storage.project_store import ProjectStore

MAX_REPAIR = 3
MAX_LLM_CALLS = 8
MAX_CLARIFY_QUESTIONS = 3
JSON_CALL_MAX_ATTEMPTS = 2  # 调用点最多 2 次尝试（JSON 解析失败 或 缺必填字段契约失败）→ 失败（§6.1）；瞬态传输重试在 client.chat() 内单独计数
# ROI #2: at most ONE validation-feedback repair of the clarify/spec output per request.
SPEC_REPAIR_MAX_ATTEMPTS = 1
SPEC_REPAIR_MAX_ERRORS = 10  # feedback carries at most 10 sanitized validation errors
SPEC_REPAIR_MAX_ECHO_CHARS = 6000  # echoed rejected spec JSON is truncated to this many chars
JSON_RETRY_MAX_ECHO_CHARS = 2000  # F1.2: echoed unparseable output is truncated to this many chars
_NO_VALUE = object()  # sentinel: no validated contract value was captured


class AgentState(str, Enum):
    IDLE = "IDLE"
    CLARIFYING = "CLARIFYING"
    SPEC_READY = "SPEC_READY"
    GENERATED = "GENERATED"
    EXECUTED = "EXECUTED"
    CHECKED = "CHECKED"
    REPAIRING = "REPAIRING"
    PREVIEW_READY = "PREVIEW_READY"
    NEEDS_HUMAN = "NEEDS_HUMAN"
    SPEC_INVALID = "SPEC_INVALID"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"


class AgentError(RuntimeError):
    def __init__(self, message: str, code: str = "AGENT_ERROR"):
        super().__init__(message)
        self.code = code


class LLMBudgetExceeded(AgentError):
    """Raised when a request would exceed MAX_LLM_CALLS."""

    def __init__(self, message: str = ""):
        super().__init__(
            message or f"LLM call budget exceeded (MAX_LLM_CALLS={MAX_LLM_CALLS}); request refused",
            code=LLM_BUDGET_EXCEEDED,
        )


class AgentLLMContractError(AgentError):
    def __init__(self, message: str):
        super().__init__(message, code="LLM_CONTRACT_ERROR")


class AgentLLMTransportError(AgentError):
    """Raised when the LLM HTTP transport still fails after bounded transient retries.

    Never mislabeled as a JSON contract error: preserves the HTTP ``status`` (None for
    timeout/network failures), the underlying client error code (rate_limited /
    timeout / server_error / auth_error / client_error / network_error), the number
    of attempts and the secret-free attempt log.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        transport_code: str | None = None,
        attempts: int = 1,
        retryable: bool = False,
        attempt_log: tuple[dict[str, Any], ...] = (),
    ):
        super().__init__(message, code="LLM_TRANSPORT_ERROR")
        self.status = status
        self.transport_code = transport_code
        self.attempts = int(attempts)
        self.retryable = bool(retryable)
        self.attempt_log: tuple[dict[str, Any], ...] = tuple(attempt_log)


class AgentConfigError(AgentError):
    def __init__(self, message: str):
        super().__init__(message, code="LLM_CONFIG_ERROR")


class AgentStateError(AgentError):
    pass


@dataclass
class AgentRunResult:
    project_id: str
    state: str
    outcome: str | None  # first_pass | post_repair | needs_human | clarifying | spec_invalid | param_edit
    version: int | None = None
    passed: bool = False
    repair_rounds: int = 0
    llm_calls: int = 0
    json_repair_attempts: int = 0
    contract_repair_attempts: int = 0
    transport_retry_attempts: int = 0
    spec_repair_attempts: int = 0
    questions: list[dict[str, Any]] = field(default_factory=list)
    spec: dict[str, Any] | None = None
    script: str | None = None
    checks: list[dict[str, Any]] = field(default_factory=list)
    measurement: dict[str, Any] | None = None
    build: dict[str, Any] | None = None
    repair_log: list[dict[str, Any]] = field(default_factory=list)
    versions: list[dict[str, Any]] = field(default_factory=list)
    state_history: list[dict[str, Any]] = field(default_factory=list)
    validation_errors: list[dict[str, Any]] = field(default_factory=list)
    contract_records: list[dict[str, Any]] = field(default_factory=list)
    error_code: str | None = None
    error_message: str | None = None
    prompt_version: str = PROMPT_VERSION
    prompt_hashes: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _compact_measure(measurement: dict[str, Any] | None) -> dict[str, Any] | None:
    if not measurement:
        return None
    return {
        "bbox_size": [round(float(x), 4) for x in measurement.get("bbox_size", [])],
        "volume": round(float(measurement.get("volume", 0.0)), 4),
        "solid_count": measurement.get("solid_count"),
        "shape_valid": measurement.get("shape_valid"),
        "holes": [
            {
                "diameter": round(float(h.get("diameter", 0.0)), 4),
                "axis_name": h.get("axis_name"),
                "center": [round(float(c), 3) for c in h.get("center", [])],
                "depth": round(float(h["depth"]), 4) if h.get("depth") is not None else None,
            }
            for h in measurement.get("holes", [])
        ],
    }


def _failed_items(run: PartRunResult, gate_fail: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not run.build.get("ok"):
        items.append(
            {
                "id": "BUILD",
                "title": "沙箱构建/执行失败",
                "status": "fail",
                "severity": "gate",
                "error_code": run.build.get("error_code"),
                "message": run.build.get("message", ""),
            }
        )
    for c in gate_fail:
        items.append(
            {
                k: c.get(k)
                for k in ("id", "title", "status", "severity", "expected", "actual", "tolerance", "method", "message")
                if c.get(k) is not None
            }
        )
    return items


def _failure_reason(run: PartRunResult, gate_fail: list[dict[str, Any]], error_code: str | None) -> str:
    if not run.build.get("ok"):
        return f"{error_code}: {run.build.get('message', '')}"[:500]
    parts = [f"{c.get('id')} {c.get('title', '')}: {c.get('message', '')}" for c in gate_fail]
    return "; ".join(parts)[:500]


def _sanitize_spec_issue(issue: dict[str, Any], *, secrets: list[str] | None = None) -> dict[str, str]:
    """One validation error reduced to secret-free, length-capped fields."""
    sec = secrets or []
    return {
        "code": redact_text(str(issue.get("code", "")), sec)[:64],
        "path": redact_text(str(issue.get("path", "$")), sec)[:160],
        "message": redact_text(str(issue.get("message", "")), sec)[:300],
    }


def _describe_json_contract_issue(exc: LLMJsonContractError) -> tuple[str, str]:
    """F1.2: short secret-free reason for a failed strict-JSON reply.

    Derived only from compact metadata (``finish_reason`` / ``has_tool_calls`` /
    ``empty_content`` / whether any raw text was returned) — never from raw tool
    arguments. Returns ``(reason, meta)``.
    """
    rec = getattr(exc, "record", None)
    finish_reason = getattr(exc, "finish_reason", None)
    if finish_reason is None and rec is not None:
        finish_reason = getattr(rec, "finish_reason", None)
    has_tool_calls = bool(
        getattr(exc, "has_tool_calls", False)
        or (rec is not None and getattr(rec, "has_tool_calls", False))
    )
    raw_text = getattr(exc, "raw_text", None)
    raw_nonblank = isinstance(raw_text, str) and bool(raw_text.strip())
    empty_content = bool(getattr(exc, "empty_content", False)) or not raw_nonblank
    fr = str(finish_reason)[:64] if finish_reason is not None else "none"

    parts: list[str] = []
    if has_tool_calls:
        parts.append(
            "上轮返回了 tool_calls 且无 JSON 正文" if empty_content else "上轮返回了 tool_calls"
        )
    if fr.lower() == "length":
        parts.append("上轮输出被截断（finish_reason=length）")
    if empty_content and not has_tool_calls:
        parts.append("上轮回复内容为空（content 为 null / 缺失 / 空串 / 全空白或非字符串）")
    if raw_nonblank and not empty_content:
        parts.append("上轮回复不是合法 JSON（JSON 语法错）")
    if not parts:
        parts.append("上轮回复无法解析为严格 JSON")
    reason = "；".join(parts)
    meta = f"finish_reason={fr}，has_tool_calls={'true' if has_tool_calls else 'false'}"
    return reason, meta


def _build_json_retry_messages(
    messages: list[dict[str, str]],
    exc: LLMJsonContractError,
    *,
    secrets: list[str] | None = None,
    max_echo_chars: int = JSON_RETRY_MAX_ECHO_CHARS,
) -> list[dict[str, str]]:
    """F1.2 private retry-feedback builder (kept OUT of ais/llm/prompts.py so the
    m3-v2 prompt/schema hash lock stays untouched).

    Original clarify/codegen/repair messages are kept unchanged; for a JSON syntax
    error the rejected text is echoed back (redacted + truncated); a short user turn
    states the sanitized reason (tool_calls without JSON text / truncated
    finish_reason=length / empty content / JSON syntax error) and asks for one strict
    JSON object. Raw tool arguments are never echoed.
    """
    sec = secrets or []
    reason, meta = _describe_json_contract_issue(exc)
    instruction = redact_text(
        "【JSON 契约修复】"
        + reason
        + f"（{meta}）。\n"
        + "请重新回复，且只输出一个严格 JSON 对象（不要 Markdown 代码围栏，不要解释文字，不要调用工具）。",
        sec,
    )
    out = list(messages)
    raw_text = getattr(exc, "raw_text", None)
    if isinstance(raw_text, str) and raw_text.strip() and not getattr(exc, "empty_content", False):
        out.append({"role": "assistant", "content": redact_text(raw_text, sec)[:max_echo_chars]})
    out.append({"role": "user", "content": instruction})
    return out


def _build_spec_repair_messages(
    messages: list[dict[str, str]],
    rejected_spec: Any,
    issues: list[dict[str, Any]],
    *,
    max_errors: int = SPEC_REPAIR_MAX_ERRORS,
    max_echo_chars: int = SPEC_REPAIR_MAX_ECHO_CHARS,
    secrets: list[str] | None = None,
) -> list[dict[str, str]]:
    """Private ROI #2 feedback builder (kept OUT of ais/llm/prompts.py so the
    m3-v2 prompt/schema hash lock stays untouched).

    Original clarify messages are kept unchanged, the rejected spec JSON is echoed
    back as the assistant turn (redacted + truncated) and a short user turn lists at
    most ``max_errors`` (10) sanitized validation errors and asks for a corrected,
    complete PartSpec v1.0 reply. The original schema/validator is NEVER relaxed.
    """
    sec = secrets or []
    try:
        spec_json = json.dumps(rejected_spec, ensure_ascii=False)
    except Exception:
        spec_json = str(rejected_spec)
    echo = redact_text(spec_json, sec)[:max_echo_chars]
    clean_issues = [_sanitize_spec_issue(i, secrets=sec) for i in (issues or [])[:max_errors]]
    instruction = (
        "【PartSpec 校验修复】你上一次输出中的 spec 未通过 PartSpec v1.0 校验（JSON Schema + 语义 S1–S12），被拒绝。\n"
        f"下面是最多 {max_errors} 条脱敏后的校验错误：\n"
        + json.dumps(clean_issues, ensure_ascii=False, indent=2)
        + "\n\n请针对这些错误修正后，重新输出一个严格 JSON 对象（不要 Markdown 代码围栏，不要解释文字），"
        '格式仍为 {"need_clarification": true|false, "questions": [...], "spec": <完整 PartSpec v1.0>}；'
        "spec 必须完整重写并严格遵守全部 PartSpec v1.0 规则，不得省略必填字段或放松约束。"
    )
    return list(messages) + [
        {"role": "assistant", "content": echo},
        {"role": "user", "content": instruction},
    ]


class SingleAgentOrchestrator:
    """Phase 1 单 Agent 闭环编排器（3 类 LLM 调用点 + 确定性工具）。"""

    def __init__(
        self,
        client: LLMClient | None,
        store: ProjectStore,
        *,
        sandbox_config: Any | None = None,
        adapter: Any | None = None,
        analytic_volume: float | None = None,
        max_repair: int = MAX_REPAIR,
        max_llm_calls: int = MAX_LLM_CALLS,
        max_clarify_questions: int = MAX_CLARIFY_QUESTIONS,
    ):
        self.client = client
        self.store = store
        self.sandbox_config = sandbox_config
        self.adapter = adapter
        self.analytic_volume = analytic_volume
        self.max_repair = int(max_repair)
        self.max_llm_calls = int(max_llm_calls)
        self.max_clarify_questions = int(max_clarify_questions)
        # per-request counters (reset at the start of every generate / confirm request)
        self.llm_calls = 0
        self.transport_retry_attempts = 0
        self.spec_repair_attempts = 0
        self._spec_repair_used = False
        self.contract_records: list[dict[str, Any]] = []
        self.state_history: list[dict[str, Any]] = []
        self.state: str = AgentState.IDLE.value

    # ------------------------------------------------------------------
    # LLM call plumbing: budget + strict-JSON retry (2 attempts per call site)
    # ------------------------------------------------------------------
    def _reset_request(self) -> None:
        self.llm_calls = 0
        self.transport_retry_attempts = 0
        self.spec_repair_attempts = 0
        self._spec_repair_used = False
        self.contract_records = []
        self.state_history = []
        self.state = AgentState.IDLE.value

    def _count_llm_call(self) -> None:
        if self.llm_calls >= self.max_llm_calls:
            raise LLMBudgetExceeded(
                f"LLM call budget exceeded: would exceed MAX_LLM_CALLS={self.max_llm_calls}; request refused"
            )
        self.llm_calls += 1

    def _call_json(
        self,
        messages: list[dict[str, str]],
        *,
        step: str,
        validate: Callable[[Any], Any] | None = None,
    ) -> LLMJsonResult:
        """Strict-JSON call with a bounded retry loop (<= JSON_CALL_MAX_ATTEMPTS attempts).

        Retries cover: unparseable JSON (LLMJsonContractError) and — when ``validate``
        is provided — valid JSON that violates the required-field contract
        (AgentLLMContractError, e.g. a CodeGen reply missing a non-empty 'script').

        The LLM-call budget is enforced through ``attempt_guard`` passed into the
        client: ``_count_llm_call`` runs right before EVERY actual HTTP request (each
        transient transport retry included), so ``llm_calls`` always equals the real
        number of HTTP requests and MAX_LLM_CALLS can never be exceeded — an over-
        budget attempt is refused with LLMBudgetExceeded without sending a request.

        Transient HTTP/transport retries happen inside the client and do NOT consume
        ``repair_rounds``, ``contract_repair_attempts`` or JSON_CALL_MAX_ATTEMPTS; they
        are reported separately via ``transport_retry_attempts``. A transport failure
        that exhausted its client-side retries raises AgentLLMTransportError
        (code LLM_TRANSPORT_ERROR, preserving the HTTP status) — never mislabeled as a
        JSON contract error.
        """
        if self.client is None:
            raise AgentConfigError("no LLM client configured for this orchestrator")
        last_error: Exception | None = None
        last_contract_value: Any = _NO_VALUE
        attempt_messages = list(messages)
        for attempt in range(1, JSON_CALL_MAX_ATTEMPTS + 1):
            try:
                res = self.client.generate_json(attempt_messages, attempt_guard=self._count_llm_call)
            except LLMJsonContractError as exc:
                self._add_transport_retries(int(getattr(exc.record, "transport_attempts", 1) or 1) - 1)
                will_retry = attempt < JSON_CALL_MAX_ATTEMPTS
                rec_dict = {
                    "step": step,
                    "attempt": attempt,
                    **exc.record.to_dict(),
                    "parse_ok": False,
                    "contract_ok": False,
                    "error_code": "LLM_CONTRACT_ERROR",
                    "error_message": redact_text(str(exc), self._feedback_secrets())[:500],
                    # counted only when an actual feedback retry is issued
                    "contract_repair_attempts": 1 if will_retry else 0,
                }
                self.contract_records.append(rec_dict)
                last_error = exc
                last_contract_value = _NO_VALUE
                if will_retry:
                    attempt_messages = _build_json_retry_messages(
                        messages, exc, secrets=self._feedback_secrets()
                    )
                continue
            except LLMConfigError as exc:
                self.contract_records.append({"step": step, "attempt": attempt, "parse_ok": False, "error_code": exc.code})
                raise AgentConfigError(str(exc)) from None
            except LLMError as exc:
                attempts = int(getattr(exc, "attempts", 1) or 1)
                attempt_log = tuple(getattr(exc, "attempt_log", ()) or ())
                self._add_transport_retries(attempts - 1)
                self.contract_records.append(
                    {
                        "step": step,
                        "attempt": attempt,
                        "parse_ok": False,
                        "error_code": exc.code,
                        "status": exc.status,
                        "retryable": bool(getattr(exc, "retryable", False)),
                        "transport_attempts": attempts,
                        "attempt_log": [dict(a) for a in attempt_log],
                    }
                )
                raise AgentLLMTransportError(
                    f"LLM transport failed for {step} after {attempts} attempt(s) "
                    f"(status={exc.status}, code={exc.code}): {exc}",
                    status=exc.status,
                    transport_code=exc.code,
                    attempts=attempts,
                    retryable=bool(getattr(exc, "retryable", False)),
                    attempt_log=attempt_log,
                ) from None
            self._add_transport_retries(int(getattr(res.response, "attempts", 1) or 1) - 1)
            if validate is not None:
                try:
                    validate(res.value)
                except AgentLLMContractError as exc:
                    will_retry = attempt < JSON_CALL_MAX_ATTEMPTS
                    self.contract_records.append(
                        {
                            "step": step,
                            "attempt": attempt,
                            **res.record.to_dict(),
                            "parse_ok": True,
                            "contract_ok": False,
                            "error_code": exc.code,
                            "error_message": str(exc)[:500],
                            # counted only when an actual repair retry is issued
                            "contract_repair_attempts": 1 if will_retry else 0,
                        }
                    )
                    last_error = exc
                    last_contract_value = res.value
                    if will_retry:
                        attempt_messages = build_contract_repair_messages(
                            messages, res.response.text, str(exc)
                        )
                    continue
            self.contract_records.append(
                {
                    "step": step,
                    "attempt": attempt,
                    **res.record.to_dict(),
                    "parse_ok": True,
                    "contract_ok": True,
                    "contract_repair_attempts": 0,
                }
            )
            return res
        contract_err = AgentLLMContractError(
            f"LLM JSON contract failed for {step} after {JSON_CALL_MAX_ATTEMPTS} attempts: {last_error}"
        )
        if last_contract_value is not _NO_VALUE:
            # keep the last parsed payload so clarify callers can fall through to the
            # SPEC_MISSING branch (consistent SPEC_INVALID transition) if needed
            contract_err.last_value = last_contract_value  # type: ignore[attr-defined]
        raise contract_err

    def _add_transport_retries(self, retries: int) -> None:
        n = int(retries or 0)
        if n > 0:
            self.transport_retry_attempts += n

    def _total_json_repair_attempts(self) -> int:
        return int(sum(int(r.get("json_repair_attempts", 0) or 0) for r in self.contract_records))

    def _total_contract_repair_attempts(self) -> int:
        return int(sum(int(r.get("contract_repair_attempts", 0) or 0) for r in self.contract_records))

    # ------------------------------------------------------------------
    # ROI #2: bounded (max 1) validation-feedback repair of clarify/spec
    # ------------------------------------------------------------------
    def _feedback_secrets(self) -> list[str]:
        cfg = getattr(self.client, "config", None) if self.client is not None else None
        key = getattr(cfg, "api_key", "") if cfg is not None else ""
        return [key] if isinstance(key, str) and key else []

    def _spec_repair_available(self) -> bool:
        if self._spec_repair_used or self.spec_repair_attempts >= SPEC_REPAIR_MAX_ATTEMPTS:
            return False
        # Budget gate: never send a repair request when it would exceed MAX_LLM_CALLS.
        return self.llm_calls < self.max_llm_calls

    def _attempt_spec_repair(
        self,
        text: str,
        hist: list[dict[str, str]],
        rejected_spec: dict[str, Any],
        issues: list[dict[str, Any]],
    ) -> Any | None:
        """Re-run clarify/spec ONCE with sanitized validation feedback (if budget allows)."""
        if not self._spec_repair_available():
            return None
        self._spec_repair_used = True
        self.spec_repair_attempts += 1
        base_messages = build_clarify_messages(text, max_questions=self.max_clarify_questions, history=hist)
        repair_messages = _build_spec_repair_messages(
            base_messages, rejected_spec, issues, secrets=self._feedback_secrets()
        )
        return self._call_clarify_json(repair_messages, step="clarify_spec_repair")

    # ------------------------------------------------------------------
    # state transitions
    # ------------------------------------------------------------------
    def _transition(self, to_state: str, reason: str) -> None:
        if self.state == to_state:  # stay in the same state (e.g. still CLARIFYING): no duplicate entry
            return
        self.state_history.append(
            {"from": self.state, "to": to_state, "reason": reason, "ts": time.time()}
        )
        self.state = to_state

    # ------------------------------------------------------------------
    # public API: generate
    # ------------------------------------------------------------------
    def generate(self, project_id: str, text: str) -> AgentRunResult:
        """User text -> Clarify/Spec -> (CLARIFYING | SPEC_READY -> ... -> PREVIEW_READY | NEEDS_HUMAN)."""
        if self.store.project_exists(project_id) is False:
            raise FileNotFoundError(f"project {project_id} does not exist")
        self._reset_request()
        meta = self.store.load_project(project_id)
        self.state = str(meta.get("state") or AgentState.IDLE.value)
        if self.state not in (AgentState.IDLE.value, "CLARIFYING", "SPEC_INVALID", "NEEDS_HUMAN"):
            # a new design request restarts from IDLE semantics
            self.state = AgentState.IDLE.value
        try:
            return self._generate_impl(project_id, text)
        except AgentError as exc:
            self._record_error(project_id, exc.code, str(exc))
            raise

    def _generate_impl(self, project_id: str, text: str) -> AgentRunResult:
        self._transition(AgentState.CLARIFYING.value, "user_text_received")
        hist: list[dict[str, str]] = []
        value = self._call_clarify_json(
            build_clarify_messages(text, max_questions=self.max_clarify_questions, history=hist),
            step="clarify_spec",
        )
        return self._handle_clarify_payload(project_id, text, value, hist)

    def _handle_clarify_payload(
        self,
        project_id: str,
        text: str,
        value: Any,
        hist: list[dict[str, str]],
        *,
        spec_repair_done: bool = False,
    ) -> AgentRunResult:
        if not isinstance(value, dict):
            raise AgentLLMContractError("clarify/spec response must be a JSON object")
        need_clar = bool(value.get("need_clarification", False))
        questions = self._normalize_questions(value.get("questions"))
        spec = value.get("spec")

        # ---- spec present: structural + semantic validation -----------------
        if isinstance(spec, dict):
            structural, sem = validate_spec(spec)
            if structural or not sem.ok:
                issues = [{"code": "SCHEMA_INVALID", "message": m, "path": "$", "severity": "error"} for m in structural]
                issues.extend(e.to_dict() for e in sem.errors)
                # ROI #2: bounded (at most ONE) validation-feedback repair of clarify/spec.
                # The original validate_spec() is re-run unchanged on the repaired output.
                if not spec_repair_done:
                    repaired_value = self._attempt_spec_repair(text, hist, spec, issues)
                    if repaired_value is not None:
                        return self._handle_clarify_payload(
                            project_id, text, repaired_value, hist, spec_repair_done=True
                        )
                try:
                    self.store.write_spec(project_id, spec)
                except Exception:  # pragma: no cover - best effort persistence
                    pass
                reason = "PartSpec failed structural/semantic validation"
                if self.spec_repair_attempts:
                    reason += f" (after {self.spec_repair_attempts} spec repair attempt)"
                self._transition(AgentState.SPEC_INVALID.value, reason)
                self._store_agent(project_id, state=AgentState.SPEC_INVALID.value, pending_questions=[], pending_text=text)
                return self._result(
                    project_id,
                    state=AgentState.SPEC_INVALID.value,
                    outcome="spec_invalid",
                    spec=spec,
                    validation_errors=issues,
                    error_code="SPEC_INVALID",
                    error_message="PartSpec failed validation: " + (issues[0]["code"] if issues else "unknown"),
                )

            self.store.write_spec(project_id, spec)

            # critical ai_default unconfirmed → blocks codegen (Spec-First gate)
            if sem.blocks_codegen:
                if not questions:
                    questions = self._derive_questions_from_spec(spec)
                questions = questions[: self.max_clarify_questions]
                self._transition(AgentState.CLARIFYING.value, "PartSpec blocks codegen: unconfirmed critical ai_default")
                self._store_agent(
                    project_id,
                    state=AgentState.CLARIFYING.value,
                    pending_questions=questions,
                    pending_text=text,
                    pending_history=hist,
                    draft_spec=spec,
                    validation_warnings=[w.to_dict() for w in sem.warnings],
                )
                return self._result(
                    project_id, state=AgentState.CLARIFYING.value, outcome="clarifying", spec=spec, questions=questions
                )

            # B1: a question that points at a parameter already confirmed by the
            # user (source=user, confirmed=true) is stale bookkeeping, not a real
            # blocker. Drop it with a warning trace; if nothing blocking remains
            # the spec falls through to SPEC_READY / CodeGen (never CLARIFYING).
            warning_trace = [w.to_dict() for w in sem.warnings]
            if questions:
                pmap = {
                    p.get("name"): p
                    for p in spec.get("parameters", [])
                    if isinstance(p, dict) and "name" in p
                }
                kept_questions: list[dict[str, Any]] = []
                for q in questions:
                    pname = q.get("parameter")
                    p = pmap.get(pname) if pname else None
                    if p is not None and p.get("source") == "user" and p.get("confirmed") is True:
                        qid = q.get("id") or "Q?"
                        warning_trace.append(
                            {
                                "code": "OPEN_QUESTION_ON_CONFIRMED_PARAM",
                                "message": (
                                    f"question {qid} targets parameter {pname!r} which is already "
                                    "source=user, confirmed=true; dropped from blocking clarification"
                                ),
                                "path": f"$.questions[{qid}]",
                                "severity": "warning",
                            }
                        )
                        continue
                    kept_questions.append(q)
                questions = kept_questions

            if need_clar and questions:
                questions = questions[: self.max_clarify_questions]
                self._transition(AgentState.CLARIFYING.value, "LLM requested clarification")
                self._store_agent(
                    project_id,
                    state=AgentState.CLARIFYING.value,
                    pending_questions=questions,
                    pending_text=text,
                    pending_history=hist,
                    draft_spec=spec,
                    validation_warnings=warning_trace,
                )
                return self._result(
                    project_id, state=AgentState.CLARIFYING.value, outcome="clarifying", spec=spec, questions=questions
                )

            # valid + codegen-ready
            self._transition(AgentState.SPEC_READY.value, "PartSpec passed structural + semantic validation; codegen unlocked")
            self._store_agent(
                project_id,
                state=AgentState.SPEC_READY.value,
                pending_questions=[],
                pending_text=text,
                validation_warnings=warning_trace,
            )
            return self._generate_and_check(project_id, spec)

        # ---- no usable spec ------------------------------------------------
        if questions:
            questions = questions[: self.max_clarify_questions]
            self._transition(AgentState.CLARIFYING.value, "LLM requested clarification (no spec draft yet)")
            self._store_agent(
                project_id,
                state=AgentState.CLARIFYING.value,
                pending_questions=questions,
                pending_text=text,
                pending_history=hist,
                draft_spec=None,
            )
            return self._result(
                project_id, state=AgentState.CLARIFYING.value, outcome="clarifying", questions=questions
            )
        # F2.1: neither a PartSpec nor questions — transition + persist SPEC_INVALID so
        # self.state and the project state agree with the returned result (never left
        # dangling in CLARIFYING).
        reason = "LLM returned neither a PartSpec nor clarification questions"
        self._transition(AgentState.SPEC_INVALID.value, reason)
        self._store_agent(
            project_id,
            state=AgentState.SPEC_INVALID.value,
            pending_questions=[],
            pending_text=text,
        )
        return self._result(
            project_id,
            state=AgentState.SPEC_INVALID.value,
            outcome="spec_invalid",
            error_code="SPEC_MISSING",
            error_message=reason,
        )

    # ------------------------------------------------------------------
    # public API: confirm (user answers clarification / unconfirmed critical ai_default)
    # ------------------------------------------------------------------
    def confirm(
        self,
        project_id: str,
        answers: dict[str, Any] | None = None,
        *,
        generate: bool = True,
    ) -> AgentRunResult:
        if not self.store.project_exists(project_id):
            raise FileNotFoundError(f"project {project_id} does not exist")
        self._reset_request()
        meta = self.store.load_project(project_id)
        state = str(meta.get("state") or AgentState.IDLE.value)
        self.state = state
        if state != AgentState.CLARIFYING.value:
            raise AgentStateError(
                f"project {project_id} has no pending clarification (state={state})", code="NOTHING_TO_CONFIRM"
            )
        try:
            return self._confirm_impl(project_id, meta, dict(answers or {}), generate=generate)
        except AgentError as exc:
            self._record_error(project_id, exc.code, str(exc))
            raise

    def _confirm_impl(
        self, project_id: str, meta: dict[str, Any], answers: dict[str, Any], *, generate: bool
    ) -> AgentRunResult:
        agent = dict(meta.get("agent") or {})
        pending_q = list(agent.get("pending_questions") or [])
        draft = agent.get("draft_spec") or self.store.read_spec(project_id)

        if isinstance(draft, dict):
            # apply numeric answers to parameters (by parameter name or by question id)
            qmap = {q.get("id"): q for q in pending_q if isinstance(q, dict)}
            spec = copy.deepcopy(draft)

            applied = 0
            for key, raw_val in answers.items():
                param_name = key
                if key in qmap and qmap[key].get("parameter"):
                    param_name = qmap[key]["parameter"]
                elif key not in {p["name"] for p in spec.get("parameters", [])} and qmap.get(key) is None:
                    raise KeyError(f"unknown confirmation target {key!r}")
                if param_name not in {p["name"] for p in spec.get("parameters", [])}:
                    continue
                value = raw_val
                if isinstance(raw_val, dict):
                    value = raw_val.get("value")
                if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
                    raise ValueError(f"answer for {param_name!r} must be numeric, got {raw_val!r}")
                try:
                    spec = confirm_parameter(
                        spec, param_name, value if value is not None else None, answer="confirmed by user"
                    )
                except SpecValidationError as exc:
                    code = exc.error_codes[0] if exc.error_codes else "SPEC_INVALID"
                    raise AgentError(f"confirmation rejected: {exc}", code=code) from None
                applied += 1
            if applied == 0 and answers:
                raise KeyError(f"no answer matched a parameter: {sorted(answers)}")
            structural, sem = validate_spec(spec)
            if structural or not sem.ok:
                issues = [{"code": "SCHEMA_INVALID", "message": m, "path": "$", "severity": "error"} for m in structural]
                issues.extend(e.to_dict() for e in sem.errors)
                raise AgentError(
                    "confirmation produced an invalid PartSpec: " + ", ".join(i["code"] for i in issues),
                    code=issues[0]["code"] if issues else "SPEC_INVALID",
                )
            self.store.write_spec(project_id, spec)
            if sem.blocks_codegen:
                remaining = self._derive_questions_from_spec(spec)[: self.max_clarify_questions]
                self._transition(AgentState.CLARIFYING.value, "some critical ai_default parameters are still unconfirmed")
                self._store_agent(project_id, state=AgentState.CLARIFYING.value, pending_questions=remaining, draft_spec=spec)
                return self._result(
                    project_id, state=AgentState.CLARIFYING.value, outcome="clarifying", spec=spec, questions=remaining
                )
            self._transition(AgentState.SPEC_READY.value, "user confirmed clarification; PartSpec codegen-ready")
            self._store_agent(project_id, state=AgentState.SPEC_READY.value, pending_questions=[], draft_spec=spec)
            if not generate:
                return self._result(project_id, state=AgentState.SPEC_READY.value, outcome=None, spec=spec)
            return self._generate_and_check(project_id, spec)

        # no spec draft: re-run clarify/spec with the user's answers appended to history
        hist = list(agent.get("pending_history") or [])
        text = str(agent.get("pending_text") or "")
        if pending_q:
            hist.append({"role": "assistant", "content": "【追问】\n" + "\n".join(f"{q.get('id')}: {q.get('question')}" for q in pending_q)})
        if answers:
            hist.append(
                {
                    "role": "user",
                    "content": "【用户回答】\n" + "\n".join(f"- {k}: {v}" for k, v in answers.items()),
                }
            )
        self._transition(AgentState.CLARIFYING.value, "user answered clarification; re-running clarify/spec")
        value = self._call_clarify_json(
            build_clarify_messages(text, max_questions=self.max_clarify_questions, history=hist),
            step="clarify_spec",
        )
        return self._handle_clarify_payload(project_id, text, value, hist)

    # ------------------------------------------------------------------
    # codegen -> sandbox -> C1-C5 -> repair loop (<=3) -> PREVIEW_READY / NEEDS_HUMAN
    # ------------------------------------------------------------------
    def _generate_and_check(self, project_id: str, spec: dict[str, Any]) -> AgentRunResult:
        # ---- CodeGen LLM call ------------------------------------------------
        gen_res = self._call_json(
            build_codegen_messages(spec),
            step="codegen",
            validate=self._extract_and_preflight_script,
        )
        script = self._extract_script(gen_res.value)
        self._transition(AgentState.GENERATED.value, "codegen script received (Spec-First gate passed)")

        repair_round = 0
        rounds_history: list[dict[str, Any]] = []
        pending_record: dict[str, Any] | None = None
        attempts: list[dict[str, Any]] = []

        while True:
            version = self.store.next_version(project_id)
            self._transition(AgentState.EXECUTED.value, f"sandbox run for v{version} (round {repair_round})")
            adir = tempfile.mkdtemp(prefix="ais-agent-run-")
            run = run_part(
                spec,
                script,
                artifact_dir=adir,
                adapter=self.adapter,
                sandbox_config=self.sandbox_config,
                analytic_volume=self.analytic_volume,
            )
            build_ok = bool(run.build.get("ok"))
            checks = list(run.checks or [])
            gate_fail = [c for c in checks if c.get("severity") == "gate" and c.get("status") == "fail"]
            passed = bool(run.passed)
            measure_compact = _compact_measure(run.measurement)
            script_sha = _sha256(script)
            error_code = None if passed else (run.build.get("error_code") if not build_ok else "CHECK_FAILED")
            self._transition(
                AgentState.CHECKED.value,
                f"v{version} evaluated: passed={passed} gate_fail={[c.get('id') for c in gate_fail]}"
                + ("" if build_ok else f" build_error={run.build.get('error_code')}"),
            )

            attempt_meta: dict[str, Any] = {
                "version": version,
                "round": repair_round,
                "passed": passed,
                "script_sha256": script_sha,
                "gate_fail_ids": [c.get("id") for c in gate_fail],
                "build_ok": build_ok,
                "error_code": error_code,
                "measurement": measure_compact,
            }
            attempts.append(attempt_meta)

            if passed:
                if pending_record is not None:
                    pending_record.update(
                        {
                            "version_after": version,
                            "measurement_after": measure_compact,
                            "script_sha256_after": script_sha,
                            "passed_after": True,
                        }
                    )
                    rounds_history.append(copy.deepcopy(pending_record))
                    pending_record = None
                repair_doc = self._repair_doc(version, repair_round, rounds_history, script_sha, passed_after=True)
                outcome = "first_pass" if repair_round == 0 else "post_repair"
                version_meta = {
                    "version": version,
                    "created_at": time.time(),
                    "status": "preview_ready",
                    "outcome": outcome,
                    "passed": True,
                    "repair_round": repair_round,
                    "llm_calls": self.llm_calls,
                    "json_repair_attempts": self._total_json_repair_attempts(),
                    "contract_repair_attempts": self._total_contract_repair_attempts(),
                    "transport_retry_attempts": self.transport_retry_attempts,
                    "spec_repair_attempts": self.spec_repair_attempts,
                    "source": "llm",
                    "script_sha256": script_sha,
                    "spec_sha256": _sha256(json.dumps(spec, sort_keys=True, ensure_ascii=False)),
                    "gate_fail_ids": [],
                    "error_code": None,
                    "prompt_version": PROMPT_VERSION,
                    "parent_version": version - 1 if version > 1 else None,
                }
                self.store.save_version(
                    project_id,
                    version,
                    spec=spec,
                    script=script,
                    artifacts={"step": run.build.get("step_path"), "stl": run.build.get("stl_path")},
                    measure=run.measurement,
                    checks=checks,
                    repair_log=repair_doc,
                    version_meta=version_meta,
                    advance_current=True,
                )
                self.store.update_project(
                    project_id,
                    state=AgentState.PREVIEW_READY.value,
                    current_version=version,
                    last_good_version=version,
                )
                self._store_agent(
                    project_id,
                    state=AgentState.PREVIEW_READY.value,
                    pending_questions=[],
                    pending_text=None,
                    pending_history=[],
                    draft_spec=spec,
                    last_run={
                        "state": AgentState.PREVIEW_READY.value,
                        "outcome": outcome,
                        "version": version,
                        "passed": True,
                        "repair_rounds": repair_round,
                        "llm_calls": self.llm_calls,
                        "json_repair_attempts": self._total_json_repair_attempts(),
                        "contract_repair_attempts": self._total_contract_repair_attempts(),
                        "transport_retry_attempts": self.transport_retry_attempts,
                        "spec_repair_attempts": self.spec_repair_attempts,
                    },
                )
                self._transition(AgentState.PREVIEW_READY.value, f"all hard gates passed ({outcome})")
                return self._result(
                    project_id,
                    state=AgentState.PREVIEW_READY.value,
                    outcome=outcome,
                    version=version,
                    passed=True,
                    repair_rounds=repair_round,
                    spec=spec,
                    script=script,
                    checks=checks,
                    measurement=run.measurement,
                    build=run.build,
                    repair_log=rounds_history,
                    versions=attempts,
                )

            # ---- failed attempt ------------------------------------------
            failed_list = _failed_items(run, gate_fail)
            failure_reason = _failure_reason(run, gate_fail, error_code)
            if pending_record is not None:
                pending_record.update(
                    {
                        "version_after": version,
                        "measurement_after": measure_compact,
                        "script_sha256_after": script_sha,
                        "passed_after": False,
                    }
                )
                rounds_history.append(copy.deepcopy(pending_record))
                pending_record = None
            repair_doc = self._repair_doc(version, repair_round, rounds_history, script_sha, passed_after=False)
            exhausted = repair_round >= self.max_repair
            version_meta = {
                "version": version,
                "created_at": time.time(),
                "status": "needs_human" if exhausted else "failed",
                "outcome": "needs_human" if exhausted else "repairing",
                "passed": False,
                "repair_round": repair_round,
                "llm_calls": self.llm_calls,
                "json_repair_attempts": self._total_json_repair_attempts(),
                "contract_repair_attempts": self._total_contract_repair_attempts(),
                "transport_retry_attempts": self.transport_retry_attempts,
                "spec_repair_attempts": self.spec_repair_attempts,
                "source": "llm",
                "script_sha256": script_sha,
                "gate_fail_ids": [c.get("id") for c in gate_fail],
                "error_code": error_code,
                "failure_reason": failure_reason,
                "prompt_version": PROMPT_VERSION,
                "parent_version": version - 1 if version > 1 else None,
            }
            self.store.save_version(
                project_id,
                version,
                spec=spec,
                script=script,
                artifacts={"step": run.build.get("step_path"), "stl": run.build.get("stl_path")},
                measure=run.measurement,
                checks=checks,
                repair_log=repair_doc,
                version_meta=version_meta,
                advance_current=False,  # keep the last usable version current
            )

            if exhausted:
                self._transition(
                    AgentState.NEEDS_HUMAN.value,
                    f"{self.max_repair} repair rounds exhausted at v{version}; last usable version preserved",
                )
                self._store_agent(
                    project_id,
                    state=AgentState.NEEDS_HUMAN.value,
                    pending_questions=[],
                    pending_text=None,
                    pending_history=[],
                    draft_spec=spec,
                    last_run={
                        "state": AgentState.NEEDS_HUMAN.value,
                        "outcome": "needs_human",
                        "version": version,
                        "passed": False,
                        "repair_rounds": repair_round,
                        "llm_calls": self.llm_calls,
                        "json_repair_attempts": self._total_json_repair_attempts(),
                        "contract_repair_attempts": self._total_contract_repair_attempts(),
                        "transport_retry_attempts": self.transport_retry_attempts,
                        "spec_repair_attempts": self.spec_repair_attempts,
                        "failed": sanitize_failed(failed_list),
                    },
                )
                return self._result(
                    project_id,
                    state=AgentState.NEEDS_HUMAN.value,
                    outcome="needs_human",
                    version=version,
                    passed=False,
                    repair_rounds=repair_round,
                    spec=spec,
                    script=script,
                    checks=checks,
                    measurement=run.measurement,
                    build=run.build,
                    repair_log=rounds_history,
                    versions=attempts,
                    error_code=error_code,
                    error_message=failure_reason,
                )

            # ---- REPAIRING (<= MAX_REPAIR) --------------------------------
            repair_round += 1
            self._transition(
                AgentState.REPAIRING.value, f"repair round {repair_round}/{self.max_repair}: failed={[c.get('id') for c in gate_fail]}"
            )
            excerpt = traceback_excerpt(run.build.get("traceback_excerpt") or "", 20) if not build_ok else ""
            rep_res = self._call_json(
                build_repair_messages(
                    spec,
                    script,
                    failed_list,
                    traceback_excerpt_text=excerpt,
                    round_no=repair_round,
                    max_rounds=self.max_repair,
                ),
                step=f"repair_{repair_round}",
                validate=self._extract_script,
            )
            new_script = self._extract_script(rep_res.value)
            fix_summary = rep_res.value.get("fix_summary") if isinstance(rep_res.value, dict) else None
            pending_record = {
                "round": repair_round,
                "version_before": version,
                "version_after": None,
                "failed": sanitize_failed(failed_list),
                "failure_reason": failure_reason,
                "error_code": error_code,
                "traceback_excerpt": excerpt,
                "script_sha256_before": script_sha,
                "script_sha256_after": _sha256(new_script),
                "measurement_before": measure_compact,
                "measurement_after": None,
                "passed_after": None,
                "fix_summary": fix_summary,
                "json_repair_attempts": rep_res.record.json_repair_attempts,
            }
            script = new_script
            self._transition(AgentState.GENERATED.value, f"repair round {repair_round} returned a new script")
            # loop continues -> GENERATED -> EXECUTED -> CHECKED

    # ------------------------------------------------------------------
    # public API: 0-LLM parameter edit recompute -> new version
    # ------------------------------------------------------------------
    def edit_params(self, project_id: str, edits: dict[str, Any]) -> AgentRunResult:
        if not self.store.project_exists(project_id):
            raise FileNotFoundError(f"project {project_id} does not exist")
        self._reset_request()
        meta = self.store.load_project(project_id)
        cur = int(meta.get("current_version", 0))
        if cur < 1 or not self.store.version_exists(project_id, cur):
            raise AgentStateError(
                f"project {project_id} has no preview-ready version to edit; run generate first",
                code="NO_USABLE_VERSION",
            )
        if not isinstance(edits, dict) or not edits:
            raise SpecEditError("edits must be a non-empty object of {parameter: number}")
        view = self.store.version_view(project_id, cur)
        spec = view["spec"]
        script = view["script"]
        self.state = str(meta.get("state") or AgentState.PREVIEW_READY.value)
        self._transition("PARAM_EDIT", f"0-LLM parameter edit from v{cur}: {sorted(edits)}")

        adir = tempfile.mkdtemp(prefix="ais-agent-param-")
        # apply_parameter_edits (inside recompute_with_edits) runs BEFORE any sandbox call:
        # out-of-range / HOLE_OUT_OF_BOUNDS / HOLE_OVERLAP / FILLET_TOO_LARGE raise SpecEditError.
        run = recompute_with_edits(
            spec,
            script,
            edits,
            artifact_dir=adir,
            sandbox_config=self.sandbox_config,
            adapter=self.adapter,
            analytic_volume=self.analytic_volume,
        )
        new_spec = run.spec
        version = self.store.next_version(project_id)
        self._transition(AgentState.EXECUTED.value, f"sandbox recompute for v{version} (0 LLM calls)")
        self._transition(AgentState.CHECKED.value, f"v{version} evaluated: passed={run.passed}")

        checks = list(run.checks or [])
        gate_fail = [c for c in checks if c.get("severity") == "gate" and c.get("status") == "fail"]
        script_sha = _sha256(script)
        passed = bool(run.passed)
        repair_doc = {
            "version": version,
            "round": 0,
            "rounds": [],
            "failed": [],
            "failure_reason": None,
            "error_code": None if passed else (run.build.get("error_code") if not run.build.get("ok") else "CHECK_FAILED"),
            "traceback_excerpt": traceback_excerpt(run.build.get("traceback_excerpt") or "", 20) if not run.build.get("ok") else "",
            "script_sha256_before": script_sha,
            "script_sha256_after": script_sha,
            "measurement_before": _compact_measure(view.get("measure")),
            "measurement_after": _compact_measure(run.measurement),
            "passed_after": passed,
            "source": "param_edit",
            "edits_applied": dict(edits),
        }
        version_meta = {
            "version": version,
            "created_at": time.time(),
            "status": "preview_ready" if passed else "needs_human",
            "outcome": "param_edit",
            "passed": passed,
            "repair_round": 0,
            "llm_calls": 0,
            "json_repair_attempts": 0,
            "contract_repair_attempts": 0,
            "transport_retry_attempts": 0,
            "spec_repair_attempts": 0,
            "source": "param_edit",
            "parent_version": cur,
            "edits_applied": dict(edits),
            "script_sha256": script_sha,
            "gate_fail_ids": [c.get("id") for c in gate_fail],
            "error_code": repair_doc["error_code"],
            "prompt_version": PROMPT_VERSION,
        }
        self.store.save_version(
            project_id,
            version,
            spec=new_spec,
            script=script,
            artifacts={"step": run.build.get("step_path"), "stl": run.build.get("stl_path")},
            measure=run.measurement,
            checks=checks,
            repair_log=repair_doc,
            version_meta=version_meta,
            advance_current=passed,
        )
        new_state = AgentState.PREVIEW_READY.value if passed else AgentState.NEEDS_HUMAN.value
        fields: dict[str, Any] = {"state": new_state}
        if passed:
            fields["current_version"] = version
            fields["last_good_version"] = version
        self.store.update_project(project_id, **fields)
        self._store_agent(
            project_id,
            state=new_state,
            last_run={
                "state": new_state,
                "outcome": "param_edit",
                "version": version,
                "passed": passed,
                "repair_rounds": 0,
                "llm_calls": 0,
                "json_repair_attempts": 0,
                "contract_repair_attempts": 0,
                "transport_retry_attempts": 0,
                "spec_repair_attempts": 0,
                "edits_applied": dict(edits),
            },
        )
        self._transition(new_state, "0-LLM param edit recompute finished")
        return self._result(
            project_id,
            state=new_state,
            outcome="param_edit",
            version=version,
            passed=passed,
            repair_rounds=0,
            spec=new_spec,
            script=script,
            checks=checks,
            measurement=run.measurement,
            build=run.build,
            repair_log=[repair_doc],
            versions=[
                {
                    "version": version,
                    "round": 0,
                    "passed": passed,
                    "script_sha256": script_sha,
                    "gate_fail_ids": [c.get("id") for c in gate_fail],
                    "edits_applied": dict(edits),
                }
            ],
            error_code=None if passed else repair_doc["error_code"],
        )

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _normalize_questions(self, questions: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not isinstance(questions, list):
            return out
        for i, q in enumerate(questions[: self.max_clarify_questions]):
            if isinstance(q, dict):
                out.append(
                    {
                        "id": str(q.get("id") or f"Q{i + 1}"),
                        "parameter": q.get("parameter") or q.get("target_id"),
                        "question": str(q.get("question") or ""),
                        "suggested_value": q.get("suggested_value", q.get("value")),
                        "unit": q.get("unit") or "mm",
                    }
                )
            elif isinstance(q, str):
                out.append(
                    {"id": f"Q{i + 1}", "parameter": None, "question": q, "suggested_value": None, "unit": "mm"}
                )
        return out

    def _derive_questions_from_spec(self, spec: dict[str, Any]) -> list[dict[str, Any]]:
        pmap = {p["name"]: p for p in spec.get("parameters", []) if isinstance(p, dict) and "name" in p}
        out: list[dict[str, Any]] = []
        for q in spec.get("open_questions", []):
            if q.get("status") != "open" or not q.get("blocking"):
                continue
            if q.get("target_kind") != "parameter":
                continue
            p = pmap.get(q.get("target_id"))
            out.append(
                {
                    "id": q.get("id") or f"Q{len(out) + 1}",
                    "parameter": q.get("target_id"),
                    "question": q.get("question") or f"请确认参数 {q.get('target_id')} 的取值",
                    "suggested_value": p.get("value") if p else None,
                    "unit": p.get("unit", "mm") if p else "mm",
                }
            )
        return out

    def _clarify_payload_is_usable(self, value: Any) -> bool:
        """F2.2: usable clarify/spec payload = JSON object carrying either a PartSpec
        dict in ``spec`` or at least one clarification question after normalization.

        A questions-only clarification (spec=null/missing) stays valid and must never
        be rejected by the strengthened contract.
        """
        if not isinstance(value, dict):
            return False
        if isinstance(value.get("spec"), dict):
            return True
        return bool(self._normalize_questions(value.get("questions")))

    def _validate_clarify_payload(self, value: Any) -> None:
        if not isinstance(value, dict):
            raise AgentLLMContractError("clarify/spec response must be a JSON object")
        if self._clarify_payload_is_usable(value):
            return
        raise AgentLLMContractError(
            "clarify/spec response must contain a PartSpec object in 'spec' or at least one "
            "clarification question in 'questions'"
        )

    def _call_clarify_json(self, messages: list[dict[str, str]], *, step: str = "clarify_spec") -> Any:
        """F2.2: clarify/spec strict-JSON call with bounded contract retry.

        A payload with neither a spec object nor questions fails
        ``_validate_clarify_payload`` and gets the existing ONE contract-repair retry
        inside ``_call_json`` (budget-gated via ``attempt_guard``, counted in
        ``contract_records``). If the final allowed attempt still lacks both, its parsed
        value is returned so ``_handle_clarify_payload`` reaches the SPEC_MISSING ->
        SPEC_INVALID branch (F2.1: transition + persisted state) instead of leaving the
        project dangling in CLARIFYING. Non-dict payloads still raise.
        """
        try:
            res = self._call_json(messages, step=step, validate=self._validate_clarify_payload)
        except AgentLLMContractError as exc:
            last_value = getattr(exc, "last_value", _NO_VALUE)
            if (
                last_value is not _NO_VALUE
                and isinstance(last_value, dict)
                and not self._clarify_payload_is_usable(last_value)
            ):
                return last_value
            raise
        return res.value

    def _extract_script(self, value: Any) -> str:
        if not isinstance(value, dict) or not isinstance(value.get("script"), str) or not value["script"].strip():
            raise AgentLLMContractError("LLM response JSON must contain a non-empty string field 'script'")
        return value["script"]

    def _extract_and_preflight_script(self, value: Any) -> str:
        script = self._extract_script(value)
        issues = lint_build123d_015(script)
        if issues:
            parts = [
                f"{iss.code} (L{iss.line}): {iss.message} Suggestion: {iss.suggestion}"
                for iss in issues
            ]
            raise AgentLLMContractError(
                "Generated script failed build123d 0.15 preflight: " + "; ".join(parts)
            )
        return script

    def _repair_doc(
        self,
        version: int,
        round_no: int,
        rounds_history: list[dict[str, Any]],
        script_sha: str,
        passed_after: bool | None = None,
    ) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "version": version,
            "round": round_no,
            "rounds": copy.deepcopy(rounds_history),
            "failed": [],
            "failure_reason": None,
            "error_code": None,
            "traceback_excerpt": "",
            "script_sha256_before": None,
            "script_sha256_after": script_sha,
            "measurement_before": None,
            "measurement_after": None,
            "passed_after": passed_after,
        }
        if rounds_history:
            last = rounds_history[-1]
            for k in (
                "failed",
                "failure_reason",
                "error_code",
                "traceback_excerpt",
                "script_sha256_before",
                "script_sha256_after",
                "measurement_before",
                "measurement_after",
                "passed_after",
            ):
                doc[k] = copy.deepcopy(last.get(k))
        return doc

    def _store_agent(self, project_id: str, **fields: Any) -> None:
        meta = self.store.load_project(project_id)
        agent = dict(meta.get("agent") or {})
        agent.update(fields)
        updates: dict[str, Any] = {"agent": agent}
        if "state" in fields:
            updates["state"] = fields["state"]
        self.store.update_project(project_id, **updates)

    def _record_error(self, project_id: str, code: str, message: str) -> None:
        try:
            meta = self.store.load_project(project_id)
            agent = dict(meta.get("agent") or {})
            agent["last_error"] = {"code": code, "message": message[:500], "ts": time.time()}
            self.store.update_project(project_id, agent=agent)
        except Exception:  # pragma: no cover - best effort
            pass

    def _result(self, project_id: str, **kw: Any) -> AgentRunResult:
        base = dict(
            project_id=project_id,
            state=self.state,
            outcome=None,
            llm_calls=self.llm_calls,
            json_repair_attempts=self._total_json_repair_attempts(),
            contract_repair_attempts=self._total_contract_repair_attempts(),
            transport_retry_attempts=self.transport_retry_attempts,
            spec_repair_attempts=self.spec_repair_attempts,
            state_history=list(self.state_history),
            contract_records=list(self.contract_records),
            prompt_version=PROMPT_VERSION,
            prompt_hashes=prompt_hashes(),
        )
        base.update(kw)
        base["state"] = kw.get("state", self.state)
        return AgentRunResult(**base)


__all__ = [
    "AgentConfigError",
    "AgentError",
    "AgentLLMContractError",
    "AgentLLMTransportError",
    "AgentRunResult",
    "AgentState",
    "AgentStateError",
    "JSON_CALL_MAX_ATTEMPTS",
    "LLMBudgetExceeded",
    "MAX_CLARIFY_QUESTIONS",
    "MAX_LLM_CALLS",
    "MAX_REPAIR",
    "SPEC_REPAIR_MAX_ATTEMPTS",
    "SPEC_REPAIR_MAX_ERRORS",
    "SingleAgentOrchestrator",
]
