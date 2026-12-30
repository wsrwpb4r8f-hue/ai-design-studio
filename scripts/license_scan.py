#!/usr/bin/env python3
"""License scan + SBOM generator for AI Design Studio.

Checks:
  1. **Zero GPL/AGPL strong-copyleft in the main dependency closure.**
     Direct dependencies come from ``pyproject.toml``; the closure is resolved
     via installed distribution metadata (``importlib.metadata``). License
     evidence is the distribution metadata (License field + classifiers) plus
     the stated license in ``THIRD_PARTY_NOTICES.md``. LGPL / weak copyleft is
     accepted ONLY when the ledger records an exception (OCCT) or an external
     independent process (not a library dependency). GPL / AGPL is always a
     violation for a main dependency.
  2. **Ledger consistency.** Every direct dependency (including dev) must be
     covered by the runtime dependency table in ``THIRD_PARTY_NOTICES.md``;
     every row in that table must carry a license and must not be strong
     copyleft; every provenance-ledger row (section 1) must be permissive.
  3. **SBOM** — emits a JSON component inventory (name, version, license
     stated in the ledger, metadata classification, direct/transitive, ledger
     coverage) plus the raw-count summary.

Usage:
    python scripts/license_scan.py [--root PATH] [--json sbom.json] [--quiet]

Exit code 0 = PASS (zero violations), 1 = violations found.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
NOTICES_NAME = "THIRD_PARTY_NOTICES.md"
PYPROJECT_NAME = "pyproject.toml"

# External non-PyPI tools allowed in the ledger (not a library dependency).
EXTERNAL_ALLOWED = {"occt", "opencascade", "freecad"}
# Weak-copyleft packages accepted only with an explicit exception/external note.
WEAK_COPYLEFT_ALLOWED = {"occt", "opencascade", "nanocct", "freecad"}

_STRONG_GPL_RE = re.compile(r"(?<![l])gpl|affero", re.IGNORECASE)
_LGPL_RE = re.compile(r"lgpl|lesser general public", re.IGNORECASE)


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def req_name(req: str) -> str:
    """Extract the distribution name from a PEP 508 requirement string."""
    m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", req)
    return normalize_name(m.group(1)) if m else ""


def classify_license(text: str | None) -> str:
    """Classify a license string into strong_copyleft / weak_copyleft / permissive / unknown."""
    if not text or not str(text).strip():
        return "unknown"
    low = str(text).lower().strip()
    if low in ("unknown", "none", "n/a"):
        return "unknown"
    if _LGPL_RE.search(low):
        return "weak_copyleft"
    if _STRONG_GPL_RE.search(low) or "general public license" in low:  # GPL (not LGPL) or AGPL/Affero
        return "strong_copyleft"
    permissive_markers = (
        "mit",
        "apache",
        "bsd",
        "isc",
        "mozilla",
        "mpl",
        "psf",
        "python software foundation",
        "isc license",
        "zlib",
        "unlicense",
        "cc0",
    )
    if any(m in low for m in permissive_markers):
        return "permissive"
    return "unknown"


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def parse_pyproject_deps(pyproject_path: Path) -> dict[str, list[str]]:
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data.get("project") or {}
    runtime = [req_name(r) for r in project.get("dependencies") or []]
    dev: list[str] = []
    for group_reqs in (project.get("optional-dependencies") or {}).values():
        dev.extend(req_name(r) for r in group_reqs or [])
    return {
        "runtime": [d for d in runtime if d],
        "dev": [d for d in dev if d],
        "all": list(dict.fromkeys([d for d in runtime if d] + [d for d in dev if d])),
    }


def _table_rows(section_text: str) -> list[list[str]]:
    rows: list[list[str]] = []
    for line in section_text.splitlines():
        line = line.strip()
        if not line.startswith("|") or not line.endswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if not cells:
            continue
        if all(re.fullmatch(r":?-{2,}:?", c or "-") for c in cells):
            continue
        if cells[0].lower() in ("source repo", "component", "source repository"):
            continue
        rows.append(cells)
    return rows


def _section(md: str, heading_prefix: str) -> str:
    lines = md.splitlines()
    out: list[str] = []
    capturing = False
    for line in lines:
        if line.startswith("## "):
            if capturing:
                break
            if line.lower().startswith(heading_prefix.lower()):
                capturing = True
                continue
        if capturing:
            if line.startswith("---"):
                break
            out.append(line)
    return "\n".join(out)


def _tokens_from_cell(cell: str) -> list[str]:
    """Package tokens: backticked identifiers, or words for non-backticked names."""
    toks = [normalize_name(t) for t in re.findall(r"`([^`]+)`", cell)]
    if toks:
        return [t for t in toks if re.match(r"^[a-z0-9][a-z0-9._-]*$", t)]
    low = cell.lower()
    if "occt" in low or "opencascade" in low or "cascade technology" in low:
        return ["occt"]
    if "freecad" in low:
        return ["freecad"]
    return []


def parse_notices_runtime_table(md: str) -> list[dict[str, Any]]:
    section = _section(md, "## 2.")
    rows = _table_rows(section)
    out: list[dict[str, Any]] = []
    for cells in rows:
        if len(cells) < 3:
            continue
        name_cell = cells[0]
        version_cell = cells[1] if len(cells) > 1 else ""
        license_cell = cells[2] if len(cells) > 2 else ""
        notes_cell = cells[3] if len(cells) > 3 else ""
        tokens = _tokens_from_cell(name_cell)
        out.append(
            {
                "name": name_cell,
                "tokens": tokens,
                "version": version_cell,
                "license_raw": license_cell,
                "license_clean": re.sub(r"\*\*|`", "", license_cell).strip(),
                "classification": classify_license(license_cell),
                "notes": notes_cell,
                "row_text": " ".join(cells).lower(),
            }
        )
    return out


def parse_provenance_rows(md: str) -> list[dict[str, Any]]:
    section = _section(md, "## 1.")
    rows = _table_rows(section)
    out = []
    for cells in rows:
        if len(cells) < 3:
            continue
        license_cell = cells[1]
        out.append(
            {
                "source": re.sub(r"\[|\]|\(|\)|`", "", cells[0]).strip(),
                "license_raw": license_cell,
                "license_clean": re.sub(r"\*\*|`", "", license_cell).strip(),
                "classification": classify_license(license_cell),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Metadata closure
# ---------------------------------------------------------------------------
def collect_installed_closure(direct: list[str]) -> dict[str, dict[str, Any]]:
    """Resolve the installed dependency closure via importlib.metadata."""
    out: dict[str, dict[str, Any]] = {}

    def walk(name: str) -> None:
        key = normalize_name(name)
        if key in out:
            return
        try:
            md = importlib_metadata.metadata(name)
            version = md.get("Version")
            reqs = md.get_all("Requires-Dist") or []
        except Exception:
            out[key] = {
                "version": None,
                "license": "",
                "classifiers": [],
                "requires": [],
                "installed": False,
            }
            return
        lic = md.get("License") or ""
        lic_expr = md.get("License-Expression") or ""
        classifiers = [c for c in (md.get_all("Classifier") or []) if "License" in c]
        # Only follow default (non-extra) requirements for the runtime closure.
        next_reqs: list[str] = []
        for raw in reqs:
            if ";" in raw:
                marker = raw.split(";", 1)[1]
                if "extra" in marker:
                    continue
            n = req_name(raw)
            if n:
                next_reqs.append(n)
        out[key] = {
            "version": version,
            "license": (lic or "").strip(),
            "license_expression": (lic_expr or "").strip(),
            "classifiers": classifiers,
            "requires": next_reqs,
            "installed": True,
        }
        for n in next_reqs:
            walk(n)

    for d in direct:
        walk(d)
    return out


def classify_metadata(info: dict[str, Any]) -> str:
    """Classify a distribution's license from expression -> classifiers -> License."""
    expr = info.get("license_expression") or ""
    if expr:
        return classify_license(expr)
    classifiers = list(info.get("classifiers") or [])
    if classifiers:
        classes = [classify_license(c) for c in classifiers]
        if "strong_copyleft" in classes:
            return "strong_copyleft"
        if "weak_copyleft" in classes:
            return "weak_copyleft"
        if "permissive" in classes:
            return "permissive"
    lic = (info.get("license") or "").strip()
    # Some wheels (e.g. scipy) embed a multi-KB third-party notices blob in the
    # License field; do not keyword-scan such a blob — first line / classifiers win.
    if len(lic) > 400:
        first = lic.splitlines()[0] if lic.splitlines() else ""
        return classify_license(first)
    return classify_license(lic)


# ---------------------------------------------------------------------------
# Scan
# ---------------------------------------------------------------------------
def scan(
    root: Path | str = REPO_ROOT,
    *,
    metadata_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run the license scan + SBOM. Returns a report dict (``ok`` True/False)."""
    root = Path(root)
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    pyproject_path = root / PYPROJECT_NAME
    notices_path = root / NOTICES_NAME
    if not pyproject_path.is_file():
        return {"ok": False, "errors": [{"code": "PYPROJECT_MISSING", "message": str(pyproject_path)}], "warnings": []}
    if not notices_path.is_file():
        return {"ok": False, "errors": [{"code": "NOTICES_MISSING", "message": str(notices_path)}], "warnings": []}

    deps = parse_pyproject_deps(pyproject_path)
    notices_md = notices_path.read_text(encoding="utf-8")
    runtime_rows = parse_notices_runtime_table(notices_md)
    provenance_rows = parse_provenance_rows(notices_md)

    if not runtime_rows:
        errors.append({"code": "NOTICES_RUNTIME_TABLE_MISSING", "message": "THIRD_PARTY_NOTICES.md §2 runtime dependency table not found"})
    if not provenance_rows:
        warnings.append({"code": "NOTICES_PROVENANCE_TABLE_MISSING", "message": "THIRD_PARTY_NOTICES.md §1 provenance ledger table not found"})

    # token -> row
    row_by_token: dict[str, dict[str, Any]] = {}
    for row in runtime_rows:
        for tok in row["tokens"]:
            row_by_token[tok] = row
        # FreeCAD is mentioned as an external process, not a table row.

    # ---- provenance ledger rows must be permissive -----------------------
    for row in provenance_rows:
        if row["classification"] == "strong_copyleft":
            errors.append(
                {
                    "code": "PROVENANCE_STRONG_COPYLEFT",
                    "message": f"provenance ledger source {row['source']!r} has strong-copyleft license {row['license_clean']!r}",
                }
            )

    # ---- runtime table rows: no strong GPL/AGPL; weak needs exception/external
    for row in runtime_rows:
        cls = row["classification"]
        if cls == "strong_copyleft":
            errors.append(
                {
                    "code": "GPL_AGPL_IN_MAIN_DEPENDENCY",
                    "message": f"ledger row {row['name']!r} has strong-copyleft license {row['license_clean']!r}",
                }
            )
        elif cls == "weak_copyleft":
            text = row["row_text"] + " " + notices_md.lower()
            has_exception = "exception" in row["row_text"] or "exception" in row["license_raw"].lower()
            has_external = any(t in EXTERNAL_ALLOWED for t in row["tokens"]) and (
                "external" in notices_md.lower() or "not a library dependency" in notices_md.lower()
            )
            if not (has_exception or has_external):
                errors.append(
                    {
                        "code": "WEAK_COPYLEFT_WITHOUT_EXCEPTION",
                        "message": f"ledger row {row['name']!r} is weak copyleft without exception/external note: {row['license_clean']!r}",
                    }
                )
        elif cls == "unknown":
            warnings.append({"code": "LEDGER_LICENSE_UNCLASSIFIED", "message": f"ledger row {row['name']!r}: could not classify {row['license_clean']!r}"})

    # ---- direct dependencies must be covered by the notices ledger --------
    for dep in deps["all"]:
        covered = dep in row_by_token or any(dep in r["row_text"] for r in runtime_rows) or any(dep in tok for tok in row_by_token)
        if not covered:
            errors.append(
                {
                    "code": "LICENSE_LEDGER_MISSING",
                    "message": f"direct dependency {dep!r} from pyproject.toml is not covered by THIRD_PARTY_NOTICES.md §2",
                }
            )

    # ---- dependency closure ------------------------------------------------
    if metadata_map is None:
        closure = collect_installed_closure(deps["all"])
    else:
        norm_map = {normalize_name(k): v for k, v in metadata_map.items()}
        closure = {}
        stack = list(deps["all"])
        while stack:
            name = normalize_name(stack.pop())
            if name in closure:
                continue
            entry = norm_map.get(name) or {"version": None, "license": "", "classifiers": [], "requires": [], "installed": False}
            closure[name] = entry
            for r in entry.get("requires") or []:
                n = req_name(r)
                if n:
                    stack.append(n)

    direct_set = set(deps["all"])
    components: list[dict[str, Any]] = []
    strong_in_main: list[str] = []

    for name in sorted(closure):
        info = closure[name]
        row = row_by_token.get(name)
        if row is None:
            # also allow substring token match
            row = next((r for tok, r in row_by_token.items() if tok in name or name in tok), None)
        meta_license_text = " ".join([info.get("license") or ""] + list(info.get("classifiers") or [])).strip()
        meta_cls = classify_metadata(info)
        ledger_license = row["license_clean"] if row else None
        ledger_cls = row["classification"] if row else "unknown"

        # Strong copyleft in metadata is a violation for EITHER direct or transitive packages.
        effective = "strong_copyleft" if (meta_cls == "strong_copyleft" or ledger_cls == "strong_copyleft") else (
            meta_cls if meta_cls != "unknown" else ledger_cls
        )
        if effective == "strong_copyleft":
            strong_in_main.append(name)
            errors.append(
                {
                    "code": "GPL_AGPL_IN_MAIN_DEPENDENCY",
                    "message": f"main dependency closure package {name!r} is strong copyleft "
                    f"(metadata={info.get('license')!r}/{info.get('classifiers')!r}, ledger={ledger_license!r})",
                }
            )
        elif effective == "weak_copyleft":
            allowed = name in WEAK_COPYLEFT_ALLOWED and (
                (row is not None and ("exception" in row["row_text"] or "external" in row["row_text"]))
                or "exception" in notices_md.lower()
            )
            if not allowed:
                errors.append(
                    {
                        "code": "WEAK_COPYLEFT_NOT_ALLOWED",
                        "message": f"package {name!r} is weak copyleft without an exception/external note",
                    }
                )
        if name in direct_set and ledger_license is None:
            errors.append({"code": "LICENSE_LEDGER_MISSING", "message": f"direct dependency {name!r} missing from ledger"})

        components.append(
            {
                "name": name,
                "version": info.get("version"),
                "direct": name in direct_set,
                "installed": bool(info.get("installed", True)),
                "license_metadata": (info.get("license") or "")[:200],
                "license_metadata_classification": meta_cls,
                "license_ledger": ledger_license,
                "license_ledger_classification": ledger_cls,
                "effective_classification": effective,
                "ledger_covered": row is not None,
            }
        )

    # ---- rows in the ledger not matching any closure package ----
    for tok, row in row_by_token.items():
        if tok in EXTERNAL_ALLOWED:
            continue
        if tok not in closure and not any(tok in c["name"] or c["name"] in tok for c in components):
            warnings.append(
                {
                    "code": "LEDGER_ROW_NOT_IN_CLOSURE",
                    "message": f"ledger row {row['name']!r} token {tok!r} is not in the installed dependency closure",
                }
            )

    ok = not errors
    direct_covered = sum(1 for d in deps["all"] if any(c["name"] == normalize_name(d) and c["ledger_covered"] for c in components))
    report: dict[str, Any] = {
        "ok": ok,
        "root": str(root),
        "direct_dependencies": deps["all"],
        "direct_dependencies_covered_by_ledger": f"{direct_covered}/{len(deps['all'])}",
        "closure_components": len(components),
        "gpl_agpl_strong_copyleft_in_main_deps": len(strong_in_main),
        "strong_copyleft_packages": strong_in_main,
        "provenance_rows": len(provenance_rows),
        "runtime_ledger_rows": len(runtime_rows),
        "raw_summary": (
            f"LICENSE_SCAN: {'PASS' if ok else 'FAIL'} — "
            f"GPL/AGPL strong copyleft in main dependency closure: {len(strong_in_main)} "
            f"(0 allowed); direct deps in THIRD_PARTY_NOTICES.md: {direct_covered}/{len(deps['all'])}; "
            f"closure components: {len(components)}; errors: {len(errors)}; warnings: {len(warnings)}"
        ),
        "errors": errors,
        "warnings": warnings,
        "sbom": {
            "format": "ais-license-scan-sbom-v1",
            "generated_by": "scripts/license_scan.py",
            "components": components,
        },
    }
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="License scan + SBOM (GPL/AGPL zero in main deps)")
    ap.add_argument("--root", default=str(REPO_ROOT))
    ap.add_argument("--json", default=None, help="write the JSON report + SBOM to this path")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    report = scan(args.root)
    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if not args.quiet:
        print(report["raw_summary"])
        for e in report["errors"]:
            print(f"  ERROR [{e['code']}] {e['message']}")
        for w in report["warnings"]:
            print(f"  warn  [{w['code']}] {w['message']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
