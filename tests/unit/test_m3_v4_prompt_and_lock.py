"""m3-v4 prompt/schema hard rule: explicit_xy origin = bbox min corner, global z.

Covers:
  1. ``PROMPT_VERSION == "m3-v4"`` and the hard rule text lives in
     ``PART_SPEC_RULES`` (positions + geometry feasibility),
     ``GENERATE_SCRIPT_PROMPT`` item 7 and
     ``docs/schema/part_spec.v1.schema.json`` ``XYPoint.description``:
     * explicit_xy (x, y) is in the plane perpendicular to ``axis`` with the
       part bounding-box minimum corner as origin;
     * ``axis=y`` / ``axis=x``: the second component is ALWAYS global z
       (measured from part bottom z=0), never a local height relative to the
       base-plate top face / vertical-plate bottom edge;
     * positive/negative example: 8 mm base + 52 mm vertical plate (60 total),
       vertical-plate hole center z=35 -> must write 35, not 27.
  2. ``docs/schema/prompt_lock.m3_v4.json`` is the new current lock
     (``lock_id=m3-v4-prompt-lock``) and verifies OK.
  3. Frozen ``prompt_lock.m3_v3.json`` (f28b6dd3...5bf94) and
     ``prompt_lock.m3_v2.json`` (8f8ce280...d19b) are preserved byte-for-byte.
  4. ``verify_prompt_lock`` still reports drift for the frozen m3-v3 lock
     against live m3-v4 prompts (historical snapshot stays inspectable).
"""

from __future__ import annotations

import json
from pathlib import Path

from ais.llm import prompts as prompts_mod
from ais.llm.prompt_lock import (
    DEFAULT_LOCK_PATH,
    HISTORICAL_M3_V2_LOCK_PATH,
    HISTORICAL_M3_V3_LOCK_PATH,
    LOCK_ID,
    sha256_file,
    verify_prompt_lock,
)

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = ROOT / "docs" / "schema" / "part_spec.v1.schema.json"
HISTORICAL_M3_V3_LOCK_SHA256 = "f28b6dd32f18795c98fe43ca4a66a909757eea6294b8064763e8f9b5b335bf94"
HISTORICAL_M3_V2_LOCK_SHA256 = "8f8ce280d3494957ce47a4675dd6eabf9fd59f339294b8a14bd0b5f6f9f8d19b"


def _xy_point_description() -> str:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return schema["$defs"]["XYPoint"]["description"]


def test_prompt_version_and_explicit_xy_rule_tokens_in_prompts():
    assert prompts_mod.PROMPT_VERSION == "m3-v4"
    rules = prompts_mod.PART_SPEC_RULES
    gen = prompts_mod.GENERATE_SCRIPT_PROMPT

    for text, label in ((rules, "PART_SPEC_RULES"), (gen, "GENERATE_SCRIPT_PROMPT"), (_xy_point_description(), "XYPoint.description")):
        assert "包围盒最小角" in text, label
        assert "全局 z" in text, label
        assert "不得" in text and "局部高度" in text, label
        assert "35" in text and "27" in text, label
        assert "52" in text and "底板" in text and "竖板" in text, label


def test_schema_xypoint_description_states_global_z_rule():
    desc = _xy_point_description()
    assert "axis=y" in desc and "axis=x" in desc
    assert "自零件底面 z=0 起算" in desc
    assert "包围盒最小角为原点" in desc


def test_m3_v4_lock_is_current_and_verifies():
    assert DEFAULT_LOCK_PATH == ROOT / "docs" / "schema" / "prompt_lock.m3_v4.json"
    assert LOCK_ID == "m3-v4-prompt-lock"
    lock = json.loads(DEFAULT_LOCK_PATH.read_text(encoding="utf-8"))
    assert lock["prompt_version"] == "m3-v4"
    assert lock["lock_id"] == "m3-v4-prompt-lock"
    assert lock["not_a_benchmark_score"] is True
    res = verify_prompt_lock(DEFAULT_LOCK_PATH)
    assert res["ok"] is True, res["mismatches"]
    assert res["mismatches"] == []
    assert res["prompt_version"] == "m3-v4"
    assert res["lock_sha256"] == sha256_file(DEFAULT_LOCK_PATH)


def test_frozen_m3_v3_and_m3_v2_locks_are_untouched():
    assert HISTORICAL_M3_V3_LOCK_PATH.is_file()
    assert sha256_file(HISTORICAL_M3_V3_LOCK_PATH) == HISTORICAL_M3_V3_LOCK_SHA256
    v3 = json.loads(HISTORICAL_M3_V3_LOCK_PATH.read_text(encoding="utf-8"))
    assert v3["lock_id"] == "m3-v3-prompt-lock" and v3["prompt_version"] == "m3-v3"

    assert HISTORICAL_M3_V2_LOCK_PATH.is_file()
    assert sha256_file(HISTORICAL_M3_V2_LOCK_PATH) == HISTORICAL_M3_V2_LOCK_SHA256
    v2 = json.loads(HISTORICAL_M3_V2_LOCK_PATH.read_text(encoding="utf-8"))
    assert v2["lock_id"] == "m3-v2-prompt-lock" and v2["prompt_version"] == "m3-v2"


def test_frozen_m3_v3_lock_reports_expected_drift_against_live_m3_v4():
    res = verify_prompt_lock(HISTORICAL_M3_V3_LOCK_PATH)
    assert res["prompt_version"] == "m3-v3"
    assert res["lock_sha256"] == HISTORICAL_M3_V3_LOCK_SHA256
    assert res["ok"] is False
    assert res["mismatches"]
