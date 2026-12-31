#!/usr/bin/env python3
"""Backward-compatible entry point for the historical ``m3-v3`` audit script name.

The canonical audit script is now ``scripts/audit_m3_v4_prompts.py`` (current
prompt surface = ``m3-v4``, lock = ``docs/schema/prompt_lock.m3_v4.json``).
This wrapper re-exports the same helpers and CLI unchanged so existing callers
that import or invoke ``audit_m3_v3_prompts.py`` keep working; it accepts the
same ``--lock-path`` option to inspect the frozen historical m3-v3 lock:

    python scripts/audit_m3_v3_prompts.py --verify-lock \
        --lock-path docs/schema/prompt_lock.m3_v3.json

The historical ``docs/schema/prompt_lock.m3_v3.json`` (and ``m3_v2.json``)
itself is kept untouched and is never rewritten by this script unless it is
passed explicitly to ``--write-lock``.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from audit_m3_v4_prompts import (  # noqa: E402,F401
    CATEGORIES,
    PARTS_DIR,
    PRIMARY_PRIORITY,
    REPO_ROOT,
    _build_parser,
    _case,
    _classify_part,
    _error_category,
    _load_spec,
    _looks_like_max_tokens,
    _observed_errors,
    main,
    replay_report,
    run_r1_r2_r3_self_check,
)

if __name__ == "__main__":
    raise SystemExit(main())
