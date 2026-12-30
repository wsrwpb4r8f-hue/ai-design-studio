"""`ais` CLI：doctor | serve | param | export。

- ``ais doctor``  —— 环境 / 引擎 / 双大脑（不打印 Key）/ 沙箱 4 要素 / 审批红线
- ``ais serve``   —— 启动 FastAPI + 静态 Web 工作台（默认仅绑 127.0.0.1）
- ``ais param``   —— 0-LLM 改参重算（写回 PartSpec → 语义校验 → 沙箱 → C1–C5 → 新版本）
- ``ais export``  —— 导出并校验指定版本产物（STEP/STL，L5 校验）
"""

from __future__ import annotations

import argparse
import importlib
import json
import platform
import shutil
import sys
from pathlib import Path
from typing import Any

from ais import __version__
from ais.approval import RED_LINE_DESCRIPTIONS
from ais.config import Settings, load_settings, public_summary
from ais.engines.build123d_adapter import ENGINE_AVAILABLE, ENGINE_VERSION, Build123dAdapter
from ais.pipeline import AgentError, SingleAgentOrchestrator
from ais.sandbox import get_backend
from ais.spec import SpecEditError
from ais.spec.schema import validator_backend
from ais.storage import ProjectStore


def _pkg_version(name: str) -> str:
    try:
        mod = importlib.import_module(name)
        return str(getattr(mod, "__version__", "installed"))
    except Exception:
        return "not installed"


def doctor_report() -> dict[str, Any]:
    settings = load_settings()
    backend = get_backend(settings.sandbox)
    return {
        "ais_version": __version__,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "engine": {
            "name": "build123d",
            "available": ENGINE_AVAILABLE,
            "build123d": ENGINE_VERSION if ENGINE_AVAILABLE else "not installed",
            "nanocct": _pkg_version("nanocct"),
            "trimesh": _pkg_version("trimesh"),
        },
        "part_spec_validator": validator_backend(),
        "llm_dual_brain": settings.llm.safe_dict(),
        "sandbox_4_elements": backend.describe(),
        "approval_red_lines": RED_LINE_DESCRIPTIONS,
        "settings": public_summary(settings),
    }


def cmd_doctor(_args: argparse.Namespace) -> int:
    report = doctor_report()
    print("AI Design Studio — doctor")
    print(f"  ais {report['ais_version']} | Python {report['python']} | {report['platform']}")
    eng = report["engine"]
    print(f"  engine: build123d={eng['build123d']} nanocct={eng['nanocct']} trimesh={eng['trimesh']} available={eng['available']}")
    print(f"  PartSpec validator: {report['part_spec_validator']}")
    llm = report["llm_dual_brain"]
    print(
        "  LLM dual brain: mode={mode} provider={provider} base_url={base_url} model={model!r} key_configured={key_configured} (key values are never printed)".format(
            **llm
        )
    )
    sb = report["sandbox_4_elements"]
    print(f"  sandbox mode: {sb['sandbox_mode']}")
    print(f"    S1 isolation : {sb['S1_isolation']['mode']}")
    print(f"    S2 network   : {sb['S2_network']['mode']} — {sb['S2_network']['detail']}")
    print(f"    S3 fs write  : {sb['S3_fs_write']['mode']} — {sb['S3_fs_write']['detail']}")
    lim = sb["S4_limits"]
    print(
        "    S4 limits    : cpu={cpu_seconds}s wall={wall_seconds}s mem={memory_mb}MB fsize={fsize_mb}MB nofile={nofile} nproc={nproc}".format(
            **lim
        )
    )
    print(f"    limitations  : {sb['limitations']}")
    print("  approval red lines (ApprovalGate, default deny, audit data/audit/approvals.jsonl):")
    for action, desc in report["approval_red_lines"].items():
        print(f"    - {action}: {desc}")
    return 0 if ENGINE_AVAILABLE else 1


# ---------------------------------------------------------------------------
# M4 CLI: serve / param / export
# ---------------------------------------------------------------------------
def _settings_for(data_dir: str | None) -> Settings:
    settings = load_settings()
    if data_dir:
        settings.data_dir = Path(data_dir).expanduser().resolve()
    return settings


def cmd_serve(args: argparse.Namespace) -> int:
    host = args.host or "127.0.0.1"
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(
            f"warning: binding to non-loopback host {host!r} exposes the local API/UI; default is 127.0.0.1 (local only)",
            file=sys.stderr,
        )
    from ais.server import run_server

    print(f"AI Design Studio web workbench → http://{host}:{args.port}/  (API docs: /api/docs)")
    run_server(host=host, port=int(args.port), data_dir=args.data_dir)
    return 0


def cmd_param(args: argparse.Namespace) -> int:
    settings = _settings_for(args.data_dir)
    store = ProjectStore(settings.data_dir)
    edits: dict[str, float | int] = {}
    for item in args.assignments:
        if "=" not in item:
            print(f"ais param: expected name=value, got {item!r}", file=sys.stderr)
            return 2
        name, raw = item.split("=", 1)
        name = name.strip()
        try:
            num = float(raw)
        except ValueError:
            print(f"ais param: value for {name!r} must be numeric, got {raw!r}", file=sys.stderr)
            return 2
        edits[name] = int(num) if num.is_integer() else num
    if not edits:
        print("ais param: at least one name=value edit is required", file=sys.stderr)
        return 2
    orch = SingleAgentOrchestrator(None, store, sandbox_config=settings.sandbox)
    try:
        res = orch.edit_params(args.project, edits)
    except (SpecEditError, AgentError, FileNotFoundError, ValueError) as exc:
        print(f"ais param failed: {exc}", file=sys.stderr)
        if isinstance(exc, SpecEditError) and exc.error_codes:
            print("  error_codes: " + ", ".join(exc.error_codes), file=sys.stderr)
        return 2
    summary = {
        "project_id": args.project,
        "version": res.version,
        "passed": res.passed,
        "outcome": res.outcome,
        "llm_calls": res.llm_calls,
        "edits_applied": edits,
        "gate_fail_ids": [c["id"] for c in res.checks if c.get("severity") == "gate" and c.get("status") == "fail"],
        "checks": [{"id": c["id"], "status": c["status"], "severity": c["severity"]} for c in res.checks],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if res.passed else 1


def cmd_export(args: argparse.Namespace) -> int:
    settings = _settings_for(args.data_dir)
    store = ProjectStore(settings.data_dir)
    try:
        meta = store.load_project(args.project)
    except (FileNotFoundError, ValueError) as exc:
        print(f"ais export failed: {exc}", file=sys.stderr)
        return 2
    version = int(args.version) if args.version else int(meta.get("current_version", 0))
    if version < 1 or not store.version_exists(args.project, version):
        print(f"ais export failed: project {args.project} has no exportable version (requested v{version})", file=sys.stderr)
        return 2
    kinds = [k.strip().lower() for k in (args.format or "step,stl").split(",") if k.strip()]
    bad = [k for k in kinds if k not in ("step", "stl")]
    if bad or not kinds:
        print(f"ais export failed: unsupported format(s) {bad}; supported: step, stl", file=sys.stderr)
        return 2
    out_dir = Path(args.out).expanduser().resolve() if args.out else (settings.data_dir / "exports" / f"{args.project}_v{version}")
    out_dir.mkdir(parents=True, exist_ok=True)
    adapter = Build123dAdapter(settings.sandbox)
    exported: dict[str, Any] = {}
    for kind in kinds:
        src = store.artifact_path(args.project, version, kind)
        if not src.exists():
            print(f"ais export failed: v{version} has no {kind} artifact", file=sys.stderr)
            return 1
        dst = out_dir / f"{args.project}_v{version}_{'part.step' if kind == 'step' else 'part.stl'}"
        shutil.copy2(src, dst)
        report = adapter.validate(str(dst), kind)
        exported[kind] = {"path": str(dst), "bytes": dst.stat().st_size, "valid": report.ok, "errors": report.errors, "details": report.details}
        if not report.ok:
            print(f"ais export failed: {kind} failed L5 validation: {report.errors}", file=sys.stderr)
            return 1
    print(json.dumps({"project_id": args.project, "version": version, "exported": exported}, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ais", description="AI Design Studio CLI")
    sub = parser.add_subparsers(dest="command")
    p_doc = sub.add_parser("doctor", help="print environment, engine, dual-brain, sandbox 4 elements, approval red lines")
    p_doc.set_defaults(func=cmd_doctor)

    p_serve = sub.add_parser("serve", help="start the FastAPI backend + static web workbench (default bind 127.0.0.1)")
    p_serve.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1 — local only)")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--data-dir", default=None, help="project data directory (default AIS_DATA_DIR or ./data)")
    p_serve.set_defaults(func=cmd_serve)

    p_param = sub.add_parser("param", help="0-LLM parameter edit recompute (writes PartSpec, sandbox rerun, C1-C5, new version)")
    p_param.add_argument("project", help="project id")
    p_param.add_argument("assignments", nargs="+", metavar="name=value", help="parameter edits, e.g. hole_d=8 length=120")
    p_param.add_argument("--data-dir", default=None)
    p_param.set_defaults(func=cmd_param)

    p_export = sub.add_parser("export", help="export and validate version artifacts (STEP/STL)")
    p_export.add_argument("project", help="project id")
    p_export.add_argument("--version", type=int, default=None, help="version number (default: current_version)")
    p_export.add_argument("--format", default="step,stl", help="comma list: step,stl")
    p_export.add_argument("--out", default=None, help="output directory")
    p_export.add_argument("--data-dir", default=None)
    p_export.set_defaults(func=cmd_export)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
