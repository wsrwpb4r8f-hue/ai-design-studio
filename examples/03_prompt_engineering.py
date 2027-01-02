#!/usr/bin/env python3
"""Example 3 — prompt engineering rules: optimize / contradiction check / route recommendation (offline).

Uses the pure-stdlib D2 rule engine (``ais.prompt_eng``): zero LLM calls, zero network,
zero API key. This is a deterministic rule-based helper, NOT a simulation or FEA.

Run from the repository root:

    python examples/03_prompt_engineering.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.prompt_eng import (  # noqa: E402
    detect_contradictions,
    optimize_prompt,
    recommend_routes,
)

SAMPLE = (
    "CNC 铣削 6061 铝合金安装支架，外廓 120×60 mm，壁厚 0.4 mm，公差 ±0.01 mm，"
    "承重 50 kg，批量 20 件，带 4 个直径 6 mm 安装孔。"
)


def main() -> int:
    print("original text:")
    print(f"  {SAMPLE}\n")

    # 1) Optimize: original text is kept verbatim, additions are labelled as assumptions/defaults.
    rev = optimize_prompt(SAMPLE)
    print(f"optimized (revision {rev.revision}, completeness={rev.completeness:.2f}, confidence={rev.confidence:.2f}):")
    print("  " + rev.optimized_text.replace("\n", "\n  "))
    print(f"assumptions: {len(rev.assumptions)} | rationale items: {len(rev.rationale)} | hash ok: {rev.verify_hash()}")
    print(f"field diff entries: {len(rev.field_diff)}\n")

    # 2) Deterministic contradiction rules (e.g. 0.4 mm wall with 50 kg load, tolerance too tight for CNC).
    report = detect_contradictions(rev.state)
    print(f"contradictions: {report['count']} (critical={report['critical_count']}, warn={report['warn_count']})")
    for item in report["contradictions"]:
        print(f"  [{item['severity']}] {item['rule_id']}: {item['message']}")
        if item.get("suggestions"):
            print(f"      suggestion: {item['suggestions'][0]}")
    print()

    # 3) Transparent rule-based route ranking (not FEA / not a price quote).
    routes = recommend_routes(rev.state)
    print(f"design routes ({routes['route_count']}), rule_based={routes['rule_based']}, fea_performed={routes['fea_performed']}:")
    for route in routes["routes"][:3]:
        print(f"  #{route['rank']} {route['name']} — score {route['total_score']:.2f} (cost tier: {route['estimated_cost_tier']})")
    print(f"recommended: {routes['recommended_route_name']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
