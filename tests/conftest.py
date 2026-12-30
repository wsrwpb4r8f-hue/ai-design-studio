"""Shared pytest fixtures for AI Design Studio M0/M1 tests.

Reference parts P01/P02/P03 (tests/parts/*.json + hand-written scripts) are
DETERMINISTIC PIPELINE REGRESSION FIXTURES — they are NOT an LLM benchmark.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PARTS_DIR = ROOT / "tests" / "parts"
SCRIPTS_DIR = PARTS_DIR / "scripts"


def load_spec(name: str) -> dict:
    return json.loads((PARTS_DIR / f"{name}.json").read_text(encoding="utf-8"))


def load_script(name: str) -> str:
    return (SCRIPTS_DIR / f"{name}.py").read_text(encoding="utf-8")


def load_part(name: str) -> tuple[dict, str]:
    return load_spec(name), load_script(name)


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return ROOT


@pytest.fixture(scope="session")
def sandbox_config(tmp_path_factory):
    from ais.sandbox import SandboxConfig

    root = tmp_path_factory.mktemp("ais-sandbox-work")
    return SandboxConfig(wall_seconds=60.0, cpu_seconds=40, workdir_root=str(root))


@pytest.fixture(scope="session")
def part_runs(tmp_path_factory, sandbox_config):
    """Run P01/P02/P03 once per test session (each ~3-4 s)."""
    from ais.pipeline import run_part

    out = {}
    for name in ("P01", "P02", "P03"):
        spec, script = load_part(name)
        adir = tmp_path_factory.mktemp(f"run-{name}")
        out[name] = run_part(spec, script, artifact_dir=adir, sandbox_config=sandbox_config)
    return out


ENCLOSURE_SCRIPT = '''from build123d import *

PARAMS = {
    "length": 120.0,
    "width": 80.0,
    "height": 40.0,
    "wall_thickness": 3.0,
    "hole_d": 4.0,
    "hole_inset": 10.0,
}


def build(params):
    L = params["length"]
    W = params["width"]
    H = params["height"]
    wall = params["wall_thickness"]
    d = params["hole_d"]
    inset = params["hole_inset"]

    with BuildPart() as bp:
        Box(L, W, H, align=(Align.CENTER, Align.CENTER, Align.MIN))
        with Locations((0, 0, wall)):
            Box(L - 2 * wall, W - 2 * wall, H, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
        with Locations(
            (inset - L / 2, inset - W / 2, wall / 2),
            (L - inset - L / 2, inset - W / 2, wall / 2),
            (inset - L / 2, W - inset - W / 2, wall / 2),
            (L - inset - L / 2, W - inset - W / 2, wall / 2),
        ):
            Cylinder(d / 2, wall, mode=Mode.SUBTRACT)
    return bp.part
'''


def enclosure_spec(wall_thickness: float = 3.0, min_wall: float = 1.0) -> dict:
    def p(name, value, lo, hi, desc, crit="critical"):
        return {
            "name": name,
            "value": value,
            "unit": "mm",
            "min": lo,
            "max": hi,
            "description": desc,
            "source": "user",
            "confirmed": True,
            "criticality": crit,
        }

    return {
        "schema_version": "1.0",
        "part_type": "enclosure",
        "title": "顶部开口外壳",
        "summary": "120×80×40 外壳，壁厚 3，底部 4×Ø4 通孔",
        "parameters": [
            p("length", 120, 10, 500, "外形长 X"),
            p("width", 80, 10, 500, "外形宽 Y"),
            p("height", 40, 5, 300, "外形高 Z"),
            p("wall_thickness", wall_thickness, 0.5, 20, "侧壁与底板厚（声明壁厚）"),
            p("hole_d", 4, 1, 20, "底孔直径"),
            p("hole_inset", 10, 1, 40, "孔中心距两边"),
        ],
        "constraints": [
            {"id": "min_wall", "kind": "min_wall", "value": min_wall, "unit": "mm", "source": "ai_default", "confirmed": False}
        ],
        "features": [
            {
                "id": "F1",
                "type": "box",
                "params": {
                    "length": {"param": "length"},
                    "width": {"param": "width"},
                    "height": {"param": "height"},
                },
            },
            {
                "id": "F2",
                "type": "through_hole",
                "params": {"diameter": {"param": "hole_d"}},
                "positions": {"kind": "corners", "inset_param": "hole_inset"},
            },
        ],
        "assumptions": [
            {"id": "A1", "text": "默认 min_wall 约束留痕", "source": "ai_default", "affects": ["min_wall"]}
        ],
        "open_questions": [],
    }


@pytest.fixture(scope="session")
def enclosure_run(tmp_path_factory, sandbox_config):
    from ais.pipeline import run_part

    spec = enclosure_spec()
    adir = tmp_path_factory.mktemp("run-P04")
    return run_part(spec, ENCLOSURE_SCRIPT, artifact_dir=adir, sandbox_config=sandbox_config)


@pytest.fixture()
def p01_spec() -> dict:
    return copy.deepcopy(load_spec("P01"))


@pytest.fixture()
def p01_script() -> str:
    return load_script("P01")
