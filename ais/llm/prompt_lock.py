"""Deterministic SHA-256 lock for the ``m3-v4`` prompt surface + PartSpec v1 schema.

Purpose
-------
Pins every public prompt template / rule constant exported by
``ais/llm/prompts.py`` (``PROMPT_VERSION``, ``PART_SPEC_RULES`` and the four
prompt templates) together with ``docs/schema/part_spec.v1.schema.json`` to a
deterministic SHA-256 snapshot stored in
``docs/schema/prompt_lock.m3_v4.json``.

The previous ``docs/schema/prompt_lock.m3_v3.json`` and
``docs/schema/prompt_lock.m3_v2.json`` are kept on disk as frozen historical
snapshots (never rewritten by this module); pass them explicitly to
``verify_prompt_lock(lock_path)`` / ``audit_m3_v4_prompts.py --lock-path`` to
inspect those historical locks.

This is an **offline integrity guard only** — it is *not* a benchmark score and
makes no LLM / network calls.  If any prompt constant or schema byte drifts,
``verify_prompt_lock()`` returns a structured ``mismatch`` list (``ok=False``)
instead of raising an ambiguous exception.

Normalization
-------------
Text is Unicode NFC-normalized, line endings are canonicalized to ``\\n``
(``\\r\\n`` / ``\\r`` -> ``\\n``), and the result is hashed as UTF-8 without BOM.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOCK_PATH = REPO_ROOT / "docs" / "schema" / "prompt_lock.m3_v4.json"
HISTORICAL_M3_V3_LOCK_PATH = REPO_ROOT / "docs" / "schema" / "prompt_lock.m3_v3.json"
HISTORICAL_M3_V2_LOCK_PATH = REPO_ROOT / "docs" / "schema" / "prompt_lock.m3_v2.json"
DEFAULT_SCHEMA_REL_PATH = "docs/schema/part_spec.v1.schema.json"
DEFAULT_SCHEMA_PATH = REPO_ROOT / DEFAULT_SCHEMA_REL_PATH
PROMPTS_MODULE_REL_PATH = "ais/llm/prompts.py"

LOCK_SCHEMA_VERSION = 1
LOCK_ID = "m3-v4-prompt-lock"
HASH_ALGORITHM = "sha256"
NORMALIZATION = "Unicode NFC; CRLF/CR -> LF; UTF-8 without BOM"

# Every public prompt constant / rule that is pinned.
LOCK_TARGETS: tuple[str, ...] = (
    "PROMPT_VERSION",
    "PART_SPEC_RULES",
    "CLARIFY_AND_SPEC_PROMPT",
    "BUILD123D_CHEATSHEET",
    "GENERATE_SCRIPT_PROMPT",
    "REPAIR_PROMPT",
)

# The four template names carried by prompts.PROMPTS / prompt_hashes().
PROMPT_TEMPLATE_NAMES: tuple[str, ...] = (
    "CLARIFY_AND_SPEC_PROMPT",
    "GENERATE_SCRIPT_PROMPT",
    "REPAIR_PROMPT",
    "BUILD123D_CHEATSHEET",
)

_TEXT_TARGETS = tuple(name for name in LOCK_TARGETS if name != "PROMPT_VERSION")


def normalize_text(text: str) -> str:
    """Canonical prompt text: NFC + ``\\n`` line endings."""
    normalized = unicodedata.normalize("NFC", str(text))
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    return normalized


def sha256_text(text: str) -> str:
    """SHA-256 of normalized UTF-8 prompt/rule text."""
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def sha256_file(path: str | Path) -> str:
    """SHA-256 of a UTF-8 text file after the same canonical normalization."""
    raw = Path(path).read_bytes()
    text = raw.decode("utf-8-sig")
    return sha256_text(text)


def _load_prompts_module(prompts_module: Any = None) -> Any:
    if prompts_module is not None:
        return prompts_module
    from ais.llm import prompts as prompts_module  # local import: keeps module import light

    return prompts_module


def _target_entry(name: str, prompts_module: Any) -> dict[str, Any]:
    value = getattr(prompts_module, name)
    text = normalize_text(value)
    entry: dict[str, Any] = {
        "kind": "constant" if name == "PROMPT_VERSION" else "prompt_text",
        "sha256": sha256_text(value),
    }
    if name == "PROMPT_VERSION":
        entry["value"] = text
    else:
        entry["chars"] = len(text)
        entry["utf8_bytes"] = len(text.encode("utf-8"))
    return entry


def build_lock_document(
    prompts_module: Any = None,
    schema_path: str | Path | None = None,
) -> dict[str, Any]:
    """Compute the current deterministic lock snapshot (pure read-only)."""
    mod = _load_prompts_module(prompts_module)
    schema_file = Path(schema_path) if schema_path is not None else DEFAULT_SCHEMA_PATH
    schema_text = normalize_text(schema_file.read_bytes().decode("utf-8-sig"))

    targets: dict[str, dict[str, Any]] = {}
    for name in LOCK_TARGETS:
        targets[name] = _target_entry(name, mod)

    prompts_registry = getattr(mod, "PROMPTS", {}) or {}
    prompt_hashes = {
        name: sha256_text(prompts_registry[name]) for name in PROMPT_TEMPLATE_NAMES if name in prompts_registry
    }
    for name in PROMPT_TEMPLATE_NAMES:
        if name not in prompts_registry:
            # Fall back to the module-level constant so the lock snapshot is still complete.
            prompt_hashes[name] = targets[name]["sha256"]

    return {
        "lock_schema_version": LOCK_SCHEMA_VERSION,
        "lock_id": LOCK_ID,
        "prompt_version": normalize_text(getattr(mod, "PROMPT_VERSION")),
        "not_a_benchmark_score": True,
        "scope": "offline prompt/schema integrity lock only; NOT an LLM benchmark score",
        "generated_by": "scripts/audit_m3_v4_prompts.py --write-lock",
        "hash_algorithm": HASH_ALGORITHM,
        "normalization": NORMALIZATION,
        "generation_basis": {
            "command": "python scripts/audit_m3_v4_prompts.py --write-lock",
            "locked_target_names": list(LOCK_TARGETS),
            "prompt_source": "ais/llm/prompts.py public prompt constants/rules (live module attributes)",
            "schema_source": DEFAULT_SCHEMA_REL_PATH,
            "normalization": NORMALIZATION,
            "excluded": "prompts.py message builders, helpers and comments are not prompt surface and are not pinned",
            "not_a_benchmark_score": True,
        },
        "source_files": {
            "prompts_module": PROMPTS_MODULE_REL_PATH,
            "schema": DEFAULT_SCHEMA_REL_PATH,
        },
        "targets": targets,
        "prompt_hashes": prompt_hashes,
        "schema": {
            "path": DEFAULT_SCHEMA_REL_PATH,
            "sha256": sha256_text(schema_text),
            "chars": len(schema_text),
            "utf8_bytes": len(schema_text.encode("utf-8")),
        },
    }


def write_lock(
    lock_path: str | Path | None = None,
    *,
    prompts_module: Any = None,
    schema_path: str | Path | None = None,
) -> dict[str, Any]:
    """Write the lock JSON (indent=2, UTF-8, trailing newline). Returns the document."""
    out_path = Path(lock_path) if lock_path is not None else DEFAULT_LOCK_PATH
    doc = build_lock_document(prompts_module=prompts_module, schema_path=schema_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return doc


def verify_prompt_lock(
    lock_path: str | Path | None = None,
    *,
    prompts_module: Any = None,
    schema_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Compare live prompt constants + schema SHA-256 against a lock file.

    Never raises for drift / missing / malformed lock: always returns a
    structured dict with ``ok`` and a ``mismatches`` list.
    """
    lpath = Path(lock_path) if lock_path is not None else DEFAULT_LOCK_PATH
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    result: dict[str, Any] = {
        "ok": False,
        "not_a_benchmark_score": True,
        "lock_path": str(lpath),
        "lock_sha256": None,
        "lock_id": None,
        "prompt_version": None,
        "checked": [],
        "mismatches": [],
    }
    mismatches: list[dict[str, Any]] = result["mismatches"]

    def mismatch(target: str, reason: str, **extra: Any) -> None:
        item: dict[str, Any] = {"target": target, "reason": reason}
        item.update(extra)
        mismatches.append(item)

    try:
        raw = lpath.read_text(encoding="utf-8")
        result["lock_sha256"] = sha256_file(lpath)
        lock = json.loads(raw)
    except FileNotFoundError:
        mismatch("lock_file", "lock_missing", path=str(lpath))
        return result
    except (OSError, UnicodeDecodeError) as exc:
        mismatch("lock_file", "lock_unreadable", detail=str(exc))
        return result
    except json.JSONDecodeError as exc:
        mismatch("lock_file", "lock_invalid_json", detail=str(exc))
        return result

    if not isinstance(lock, dict) or not isinstance(lock.get("targets"), dict) or not isinstance(lock.get("schema"), dict):
        mismatch("lock_file", "lock_malformed", detail="expected object with 'targets' and 'schema' objects")
        return result

    result["lock_id"] = lock.get("lock_id")
    result["prompt_version"] = lock.get("prompt_version")

    try:
        mod = _load_prompts_module(prompts_module)
    except Exception as exc:  # pragma: no cover - defensive
        mismatch("prompts_module", "import_failed", detail=str(exc))
        return result

    live_version = normalize_text(getattr(mod, "PROMPT_VERSION", ""))
    if lock.get("prompt_version") != live_version:
        mismatch(
            "prompt_version",
            "prompt_version_mismatch",
            expected=lock.get("prompt_version"),
            actual=live_version,
        )
    result["checked"].append("prompt_version")

    # 1) Every pinned target must exist in the lock and match the live constant.
    locked_targets: dict[str, Any] = lock["targets"]
    for name in LOCK_TARGETS:
        if name not in locked_targets or not isinstance(locked_targets[name], dict):
            mismatch(name, "missing_target", expected="present in lock", actual="missing")
            continue
        expected_sha = locked_targets[name].get("sha256")
        actual_sha = sha256_text(getattr(mod, name, "")) if hasattr(mod, name) else None
        result["checked"].append(name)
        if name == "PROMPT_VERSION":
            if locked_targets[name].get("value") != live_version:
                mismatch(
                    name,
                    "value_mismatch",
                    expected=locked_targets[name].get("value"),
                    actual=live_version,
                )
        if expected_sha != actual_sha:
            mismatch(name, "sha256_mismatch", expected=expected_sha, actual=actual_sha)

    unexpected = sorted(set(locked_targets) - set(LOCK_TARGETS))
    for name in unexpected:
        mismatch(name, "unexpected_target", detail="target present in lock but not part of LOCK_TARGETS")

    # 2) Registry hashes (prompts.PROMPTS / prompt_hashes) must agree with the lock.
    locked_hashes = lock.get("prompt_hashes") if isinstance(lock.get("prompt_hashes"), dict) else {}
    registry = getattr(mod, "PROMPTS", {}) or {}
    for name in PROMPT_TEMPLATE_NAMES:
        if name not in registry:
            mismatch(name, "missing_prompt_registry_entry", detail="PROMPTS lacks this template")
            continue
        if name not in locked_hashes:
            mismatch(name, "missing_registry_hash", detail="lock prompt_hashes lacks this template")
            continue
        expected_sha = locked_hashes[name]
        actual_sha = sha256_text(registry[name])
        if expected_sha != actual_sha:
            mismatch(name, "registry_sha256_mismatch", expected=expected_sha, actual=actual_sha)
    for name in sorted(set(locked_hashes) - set(PROMPT_TEMPLATE_NAMES)):
        mismatch(name, "unexpected_registry_hash")
    result["checked"].append("prompt_hashes")

    # 3) Schema file lock.
    schema_entry = lock["schema"]
    schema_file = Path(schema_path) if schema_path is not None else root / str(schema_entry.get("path") or DEFAULT_SCHEMA_REL_PATH)
    expected_schema_sha = schema_entry.get("sha256")
    if not schema_file.exists():
        mismatch("schema", "schema_missing", path=str(schema_file), expected=expected_schema_sha, actual=None)
    else:
        try:
            actual_schema_sha = sha256_file(schema_file)
        except (OSError, UnicodeDecodeError) as exc:
            mismatch("schema", "schema_unreadable", path=str(schema_file), detail=str(exc))
        else:
            if actual_schema_sha != expected_schema_sha:
                mismatch(
                    "schema",
                    "sha256_mismatch",
                    path=str(schema_file),
                    expected=expected_schema_sha,
                    actual=actual_schema_sha,
                )
    result["checked"].append("schema")

    result["ok"] = not mismatches
    return result


__all__ = [
    "DEFAULT_LOCK_PATH",
    "DEFAULT_SCHEMA_PATH",
    "DEFAULT_SCHEMA_REL_PATH",
    "HISTORICAL_M3_V2_LOCK_PATH",
    "HISTORICAL_M3_V3_LOCK_PATH",
    "LOCK_ID",
    "LOCK_TARGETS",
    "PROMPT_TEMPLATE_NAMES",
    "build_lock_document",
    "normalize_text",
    "sha256_file",
    "sha256_text",
    "verify_prompt_lock",
    "write_lock",
]
