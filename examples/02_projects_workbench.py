#!/usr/bin/env python3
"""Example 2 — project / version workbench: immutable snapshots, branches, diff, rollback (offline).

Uses the pure-stdlib C6 workbench (``ais.projects``) inside a temporary data directory.
No API key, no network, no third-party service.

Run from the repository root:

    python examples/02_projects_workbench.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.projects.workbench import ProjectWorkbench  # noqa: E402


def main() -> int:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp(prefix="ais-example-02-"))
    wb = ProjectWorkbench(root)
    pid = "demo_bracket"

    project = wb.create_project("Demo mounting bracket", project_id=pid, description="Example project")
    print(f"created project {project['project_id']} ({project['name']})")

    v1 = wb.commit_version(
        pid,
        params={"length": 100.0, "width": 60.0, "thickness": 8.0, "hole_d": 6.0},
        checks={"C1": "pass", "C4": "pass"},
        message="v1 baseline",
    )
    v2 = wb.commit_version(
        pid,
        params={"length": 120.0, "width": 60.0, "thickness": 8.0, "hole_d": 8.0},
        checks={"C1": "pass", "C4": "pass"},
        message="v2 longer plate with bigger holes",
    )
    print(f"committed {v1['version_id']} and {v2['version_id']} on branch main")

    branch = wb.create_branch(pid, "exp-light", from_version_id=v1["version_id"], note="what-if branch")
    print(f"branch {branch['name']} starts at {branch['head_version_id']}")

    diff = wb.diff_versions(pid, v1["version_id"], v2["version_id"])
    print("diff v1 -> v2 (params):")
    print(json.dumps(diff["params"], ensure_ascii=False, indent=2, sort_keys=True))

    rollback = wb.rollback_to(pid, "main", v1["version_id"], message="revert to v1 parameters")
    new_id = rollback["version"]["version_id"]
    print(
        f"rollback: main head is now {new_id} (rolled_back_from={rollback['version'].get('rolled_back_from')}, "
        f"history_preserved={rollback['history_preserved']})"
    )

    integrity = wb.verify_integrity(pid)
    print(f"integrity: ok={integrity['ok']} checked_versions={integrity['checked_versions']} branches={integrity['branch_count']}")
    print(f"data directory: {root}")
    return 0 if integrity["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
