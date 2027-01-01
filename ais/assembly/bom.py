"""Phase 3 第一棒：BOM 物料清单（结构化 JSON + UTF-8 BOM CSV + 总重汇总）。

零假数值：
  * 单件质量 / 体积 / 包围盒 / 表面积来自真实 STEP B-rep 或 STL 网格实测
    （复用 ``ais.engineering.advisor.analyze`` 与 ``ais.engineering.materials`` 材料密度库）；
  * 同 ``part_number`` + 同材料 + 同几何签名的零件行合并并累加 ``quantity``；
  * 缺几何 / 未知材料 / 缺材料时该行 ``unit_mass_g=None``、``subtotal_mass_g=None``、
    ``status="incomplete"``，**绝不编 0 g 进总重**；
  * ``total_mass_known_g`` 只累加完整行的已知小计，另单列 ``incomplete_items_count``。
  * ``total_mass_range_known_g`` 口径（#455 写死）：按各完整行材料密度参考区间
    min / max 分别累加的**包络极值**（envelope extremes），**非统计置信区间**；
    ``total_mass_known_g``（typical）用典型密度，故可能不在区间正中。
    缺数据的 incomplete 行（缺几何 / 未知材料 / 缺 material_id）质量留空（None），
    绝不编 0 g，也不计入 ``total_mass_known_g`` / ``total_mass_range_known_g``。
  * CSV 以 UTF-8 BOM（``\\ufeff``）开头，Excel 可直接打开（中文不乱码）。
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from ais.assembly.interference import AssemblyPart, normalize_parts
from ais.engineering.advisor import analyze
from ais.engineering.materials import get_material

BOM_CSV_COLUMNS = [
    "No.",
    "Part Number",
    "Name",
    "Material ID",
    "Material",
    "Qty",
    "Unit Volume (mm3)",
    "Unit Surface Area (mm2)",
    "BBox (mm)",
    "Unit Mass (g)",
    "Subtotal Mass (g)",
    "Geometry Source",
    "Process Note",
    "Status",
    "Notes",
]


def _r(x: Any, nd: int = 4) -> float | None:
    if x is None:
        return None
    v = round(float(x), nd)
    return 0.0 if v == 0 else v


def _fmt_num(v: Any, nd: int = 4) -> str:
    if v is None:
        return ""
    return f"{float(v):.{nd}f}"


def _geometry_signature(geom: Mapping[str, Any] | None) -> str | None:
    """Stable fingerprint from real measured geometry (volume, area, bbox)."""
    if not geom or geom.get("status") != "ok":
        return None
    vol = geom.get("volume_mm3")
    area = geom.get("surface_area_mm2")
    bbox = geom.get("bbox_size_mm")
    if vol is None or bbox is None:
        return None
    return "vol={:.3f};area={:.3f};bbox={}".format(
        float(vol),
        float(area) if area is not None else -1.0,
        ",".join(f"{float(x):.3f}" for x in bbox),
    )


def _resolve_geometry_file(part: AssemblyPart) -> tuple[str | None, str | None, str | None]:
    """Return (kind, path, reason). kind in {'step','stl'} or (None, None, reason)."""
    reasons: list[str] = []
    if part.step_path:
        p = Path(part.step_path)
        if p.is_file():
            return "step", str(p), None
        reasons.append(f"STEP file not found: {part.step_path}")
    if part.stl_path:
        p = Path(part.stl_path)
        if p.is_file():
            return "stl", str(p), None
        reasons.append(f"STL file not found: {part.stl_path}")
    if not reasons:
        reasons.append("no STEP or STL geometry provided")
    return None, None, "; ".join(reasons)


def _measure_part(
    part: AssemblyPart,
    cache: dict[tuple[str, str, str | None], dict[str, Any]],
    sandbox_config: Any | None = None,
) -> dict[str, Any]:
    """Measure one part via real geometry (advisor.analyze). Honest incomplete on failure."""
    kind, path, geo_reason = _resolve_geometry_file(part)
    result: dict[str, Any] = {
        "geometry_kind": kind,
        "geometry_path": path,
        "geometry_available": kind is not None,
        "volume_mm3": None,
        "surface_area_mm2": None,
        "bbox_size_mm": None,
        "mass_g": None,
        "mass_range_g": None,
        "density_g_cm3": None,
        "material_name": None,
        "material_process_note": None,
        "geometry_signature": None,
        "status": "incomplete",
        "notes": [],
        "mass_basis": None,
    }
    notes: list[str] = result["notes"]

    material = None
    if part.material_id:
        material = get_material(part.material_id)
        if material is None:
            notes.append(f"unknown material_id {part.material_id!r}")
        else:
            result["material_name"] = material["name"]
            result["density_g_cm3"] = float(material["density_g_cm3"])
            proc_note = material.get("processes_note") or ""
            typ = material.get("typical_processes") or []
            result["material_process_note"] = (
                f"{proc_note}" if proc_note else (f"typical_processes: {', '.join(typ)}" if typ else None)
            )
    else:
        notes.append("missing material_id (cannot compute mass without density)")

    if kind is None:
        notes.append(geo_reason or "geometry unavailable")
        return result

    mat_for_analyze = part.material_id if material is not None else None
    cache_key = (kind, str(Path(path).resolve()), mat_for_analyze)
    report = cache.get(cache_key)
    if report is None:
        kwargs: dict[str, Any] = {"material_id": mat_for_analyze, "process": "auto"}
        if kind == "step":
            kwargs["step_path"] = path
        else:
            kwargs["stl_path"] = path
        if sandbox_config is not None:
            kwargs["sandbox_config"] = sandbox_config
        try:
            report = analyze(**kwargs)
            cache[cache_key] = report
        except Exception as exc:
            notes.append(f"geometry analysis failed: {type(exc).__name__}: {exc}")
            return result

    geom = report.get("geometry") or {}
    if geom.get("status") == "ok":
        result["volume_mm3"] = _r(geom.get("volume_mm3"), 4)
        result["surface_area_mm2"] = _r(geom.get("surface_area_mm2"), 4)
        bb = geom.get("bbox_size_mm")
        result["bbox_size_mm"] = [_r(x, 4) for x in bb] if bb is not None else None
        result["geometry_signature"] = _geometry_signature(geom)
    else:
        notes.append("geometry measurement unavailable (no valid volume/bbox)")

    mass_item = (report.get("items") or {}).get("mass_g") or {}
    if mass_item.get("status") == "info" and mass_item.get("value") is not None:
        result["mass_g"] = _r(mass_item.get("value"), 4)
        details = mass_item.get("details") or {}
        rng = details.get("range_g")
        if isinstance(rng, (list, tuple)) and len(rng) == 2:
            result["mass_range_g"] = [_r(rng[0], 4), _r(rng[1], 4)]
        result["mass_basis"] = mass_item.get("basis")
    else:
        msg = mass_item.get("message") or "mass unavailable"
        if msg not in notes:
            notes.append(str(msg))

    if result["mass_g"] is not None and not notes:
        result["status"] = "ok"
    elif result["mass_g"] is not None and notes:
        # Geometry/mass computed but some input issue noted; keep incomplete only if mass missing
        # (material issues that block mass are already reflected in mass_item status).
        if material is not None:
            result["status"] = "ok"
    return result


def build_bom(
    parts: Sequence["AssemblyPart | Mapping[str, Any]"],
    *,
    sandbox_config: Any | None = None,
) -> dict[str, Any]:
    """Build a structured BOM from assembly parts.

    Raises ValueError for invalid part list / duplicate part_id (same rules as interference).
    """
    norm = normalize_parts(parts)
    cache: dict[tuple[str, str, str | None], dict[str, Any]] = {}
    measured: list[tuple[AssemblyPart, dict[str, Any]]] = [(p, _measure_part(p, cache, sandbox_config)) for p in norm]

    # ---- group rows: same part_number (or part_id when absent) + material + geometry
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    order: list[tuple[str, str, str]] = []
    warnings: list[str] = []
    for idx, (p, m) in enumerate(measured):
        identity = (p.part_number or p.part_id).strip()
        mat_key = (p.material_id or "").strip()
        sig = m.get("geometry_signature")
        if sig is None:
            # No measurable geometry: only merge identical missing/file identity
            if m.get("geometry_path"):
                sig = f"file:{Path(m['geometry_path']).resolve()}"
            elif m.get("geometry_available") is False and m.get("geometry_kind") is None:
                sig = f"missing:{p.part_id}"
            else:
                sig = f"unmeasured:{p.part_id}"
        key = (identity, mat_key, sig)
        if key not in groups:
            order.append(key)
            groups[key] = {
                "identity": identity,
                "material_id": p.material_id,
                "members": [],
            }
        groups[key]["members"].append((p, m))

    rows: list[dict[str, Any]] = []
    for row_no, key in enumerate(order, start=1):
        grp = groups[key]
        members: list[tuple[AssemblyPart, dict[str, Any]]] = grp["members"]
        first_p, first_m = members[0]
        qty = sum(int(p.quantity) for p, _ in members)

        notes: list[str] = []
        status = "ok"
        for p, m in members:
            if m["status"] != "ok":
                status = "incomplete"
            for nt in m.get("notes") or []:
                if nt not in notes:
                    notes.append(nt)
        if len(members) > 1:
            # merging only when geometry fingerprint is comparable (not missing/unmeasured fallback)
            sig = key[2]
            if sig.startswith("missing:") or sig.startswith("unmeasured:"):
                # these only merge when same part_id anyway; no note needed
                pass

        unit_volume = first_m.get("volume_mm3")
        unit_area = first_m.get("surface_area_mm2")
        bbox = first_m.get("bbox_size_mm")
        unit_mass = first_m.get("mass_g") if status == "ok" else None
        subtotal = _r(unit_mass * qty, 4) if (status == "ok" and unit_mass is not None) else None
        unit_range = first_m.get("mass_range_g")
        subtotal_range = (
            [_r(float(unit_range[0]) * qty, 4), _r(float(unit_range[1]) * qty, 4)]
            if (status == "ok" and isinstance(unit_range, list) and len(unit_range) == 2)
            else None
        )

        spec_notes: list[str] = []
        for p, _ in members:
            s = (p.spec_notes or "").strip()
            if s and s not in spec_notes:
                spec_notes.append(s)
        process_note_parts: list[str] = []
        if first_m.get("material_process_note"):
            process_note_parts.append(str(first_m["material_process_note"]))
        if spec_notes:
            process_note_parts.append("; ".join(spec_notes))

        rows.append(
            {
                "row_no": row_no,
                "part_number": grp["identity"],
                "name": first_p.name,
                "material_id": first_p.material_id,
                "material_name": first_m.get("material_name"),
                "quantity": qty,
                "source_part_ids": [p.part_id for p, _ in members],
                "unit_volume_mm3": unit_volume,
                "unit_surface_area_mm2": unit_area,
                "bbox_size_mm": bbox,
                "unit_mass_g": unit_mass,
                "subtotal_mass_g": subtotal,
                "unit_mass_range_g": unit_range if status == "ok" else None,
                "subtotal_mass_range_g": subtotal_range,
                "density_g_cm3": first_m.get("density_g_cm3"),
                "geometry_source": first_m.get("geometry_kind"),
                "mass_basis": first_m.get("mass_basis") if status == "ok" else None,
                "process_note": " | ".join(process_note_parts) if process_note_parts else None,
                "status": status,
                "notes": "; ".join(notes) if notes else None,
            }
        )

    # duplicate part_number with differing material/geometry → warning
    by_pn: dict[str, set[tuple[str, str]]] = {}
    for key in order:
        by_pn.setdefault(key[0], set()).add((key[1], key[2]))
    for pn, variants in by_pn.items():
        if len(variants) > 1:
            warnings.append(
                f"part_number {pn!r} appears with {len(variants)} different material/geometry combinations; kept as separate rows"
            )

    ok_rows = [r for r in rows if r["status"] == "ok"]
    bad_rows = [r for r in rows if r["status"] != "ok"]
    total_known = _r(sum(float(r["subtotal_mass_g"]) for r in ok_rows), 4)
    ranges = [r["subtotal_mass_range_g"] for r in ok_rows if r.get("subtotal_mass_range_g")]
    # #455: envelope extremes — sum of each complete row's density-range min / max,
    # NOT a statistical confidence interval; typical mass may sit off-center.
    total_range = (
        [_r(sum(float(x[0]) for x in ranges), 4), _r(sum(float(x[1]) for x in ranges), 4)] if ranges else None
    )
    known_vol = _r(sum(float(r["unit_volume_mm3"]) * int(r["quantity"]) for r in ok_rows if r.get("unit_volume_mm3") is not None), 4)

    status = "complete" if not bad_rows else "incomplete"
    return {
        "schema_version": "1.0",
        "module": "bom",
        "title": "BOM 物料清单（真实几何实测 + 材料密度库 + 总重汇总）",
        "disclaimer": (
            "质量 = 实测体积 × 材料典型参考密度（实际批号有波动）；"
            "缺几何或未知材料的行标 incomplete 且不计入 total_mass_known_g，绝不编 0 g。"
        ),
        "rows": rows,
        "total_rows": len(rows),
        "total_quantity": int(sum(int(r["quantity"]) for r in rows)),
        "total_mass_known_g": total_known,
        "total_mass_range_known_g": total_range,
        "total_volume_known_mm3": known_vol,
        "incomplete_items_count": len(bad_rows),
        "incomplete_rows": [r["row_no"] for r in bad_rows],
        "incomplete_part_numbers": [r["part_number"] for r in bad_rows],
        "status": status,
        "warnings": warnings,
    }


def bom_to_json(bom: Mapping[str, Any]) -> str:
    """Serialize a BOM result to pretty UTF-8 JSON."""
    return json.dumps(bom, ensure_ascii=False, indent=2)


def bom_to_csv(bom: Mapping[str, Any]) -> str:
    """Serialize a BOM result to CSV text with UTF-8 BOM (Excel-friendly)."""
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(BOM_CSV_COLUMNS)
    for r in bom.get("rows", []):
        bbox = r.get("bbox_size_mm")
        bbox_txt = " x ".join(f"{float(x):.3f}" for x in bbox) if bbox else ""
        unit_mass = r.get("unit_mass_g")
        subtotal = r.get("subtotal_mass_g")
        w.writerow(
            [
                r.get("row_no"),
                r.get("part_number") or "",
                r.get("name") or "",
                r.get("material_id") or "",
                r.get("material_name") or "",
                r.get("quantity"),
                _fmt_num(r.get("unit_volume_mm3"), 3),
                _fmt_num(r.get("unit_surface_area_mm2"), 3),
                bbox_txt,
                _fmt_num(unit_mass, 4),
                _fmt_num(subtotal, 4),
                r.get("geometry_source") or "",
                r.get("process_note") or "",
                r.get("status") or "",
                r.get("notes") or "",
            ]
        )
    # Total row (known mass only; incomplete rows explicitly excluded)
    w.writerow(
        [
            "",
            "TOTAL",
            f"Known total ({bom.get('total_rows', 0)} rows, {bom.get('incomplete_items_count', 0)} incomplete excluded)",
            "",
            "",
            bom.get("total_quantity", 0),
            "",
            "",
            "",
            "",
            _fmt_num(bom.get("total_mass_known_g"), 4) if bom.get("total_rows", 0) > bom.get("incomplete_items_count", 0) else "",
            "",
            "",
            bom.get("status", ""),
            f"incomplete_rows={bom.get('incomplete_rows', [])}",
        ]
    )
    return "\ufeff" + buf.getvalue()


__all__ = ["BOM_CSV_COLUMNS", "bom_to_csv", "bom_to_json", "build_bom"]
