"""Strict JSON parsing with deterministic contract-layer repair + explicit counting.

Only strict JSON is accepted; when the model violates the contract we try a
fixed, deterministic sequence of local repairs and count EVERY repair applied
in ``json_repair_attempts`` (never hidden — written to LlmContractRecord and
benchmark reports):

  1. strip ```json ... ``` code fences
  2. extract the first balanced JSON object / array from surrounding prose
  3. remove trailing commas before ``}`` / ``]``
  4. Python literals True/False/None -> true/false/null
  5. single-quoted strings -> double-quoted strings
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.S)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_PY_TRUE_RE = re.compile(r"\bTrue\b")
_PY_FALSE_RE = re.compile(r"\bFalse\b")
_PY_NONE_RE = re.compile(r"\bNone\b")
_SINGLE_QUOTE_RE = re.compile(r"'([^'\"\n]{0,400}?)'")


class JSONParseError(ValueError):
    def __init__(self, message: str, attempts: int, repairs: list[str]):
        super().__init__(message)
        self.json_repair_attempts = attempts
        self.repairs = repairs


def _strip_code_fence(s: str) -> str:
    m = _FENCE_RE.search(s)
    return m.group(1).strip() if m else s


def _extract_balanced(s: str) -> str:
    start = None
    for i, ch in enumerate(s):
        if ch in "{[":
            start = i
            break
    if start is None:
        return s
    open_ch = s[start]
    close_ch = "}" if open_ch == "{" else "]"
    depth = 0
    in_str = False
    esc = False
    quote = ""
    for i in range(start, len(s)):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
            continue
        if ch in "\"'":
            in_str = True
            quote = ch
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return s[start : i + 1]
    return s


def _remove_trailing_commas(s: str) -> str:
    return _TRAILING_COMMA_RE.sub(r"\1", s)


def _python_literals(s: str) -> str:
    s = _PY_TRUE_RE.sub("true", s)
    s = _PY_FALSE_RE.sub("false", s)
    s = _PY_NONE_RE.sub("null", s)
    return s


def _single_to_double(s: str) -> str:
    return _SINGLE_QUOTE_RE.sub(lambda m: '"' + m.group(1).replace('"', '\\"') + '"', s)


REPAIR_STRATEGIES: list[tuple[str, Callable[[str], str]]] = [
    ("strip_code_fence", _strip_code_fence),
    ("extract_balanced_json", _extract_balanced),
    ("remove_trailing_commas", _remove_trailing_commas),
    ("python_literals", _python_literals),
    ("single_to_double_quotes", _single_to_double),
]


def parse_json_strict(raw: str) -> tuple[Any, int, list[str]]:
    """Parse strict JSON; on failure apply counted deterministic repairs.

    Returns ``(value, json_repair_attempts, repairs_applied)``.
    Raises ``JSONParseError`` (with attempts/repairs) if no strategy works.
    """
    if not isinstance(raw, str):
        raise JSONParseError("response is not a string", 0, [])
    current = raw.strip()
    try:
        return json.loads(current), 0, []
    except Exception as first_err:
        last_err: Exception = first_err

    applied: list[str] = []
    for name, fn in REPAIR_STRATEGIES:
        try:
            candidate = fn(current)
        except Exception:
            continue
        if candidate == current:
            continue
        current = candidate
        applied.append(name)
        try:
            return json.loads(current), len(applied), applied
        except Exception as err:
            last_err = err
            continue

    raise JSONParseError(
        f"could not parse JSON even after {len(applied)} deterministic repair(s): {last_err}",
        len(applied),
        applied,
    )
