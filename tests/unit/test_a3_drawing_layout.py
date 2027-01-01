"""A3 工程图排版 polish 回归测试（选项 B 第一棒，分支 feat/polish-a3-drawing-layout）。

用独立的 SVG 几何解析（不调用 drawing_svg 内部布局函数）实测证明 P01/P02/P03：
  * 自动选择标准比例且较改前明显放大（P01/P02 1:1 → 3:2；P03 1:2 → 1:1），
    视图总面积与图幅占比明显提升；
  * 全部原有尺寸数值标注零丢失、零错误（值 / 文本 / 视图 / 方向 / 图面长度逐项核对）；
  * 所有视图、视图文字、尺寸线/箭头/文字均在图框内且与标题栏/彼此零重叠；
  * 标题栏字体层级清晰、字段齐全、文字不超出单元格不裁切；
  * 第一角 / 第三角与不含等轴测变体仍合法、无重叠；
  * 生成合法可解析 SVG（XML）。
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET

import pytest

from ais.assembly import generate_drawing_svg

SVG_NS = "{http://www.w3.org/2000/svg}"
PAGE_W, PAGE_H = 420.0, 297.0
FRAME = 10.0
TITLE_W, TITLE_H = 180.0, 56.0
CHECK_CLEARANCE = 5.0  # layout guarantees LAYOUT_CLEARANCE = 6 mm; leave 1 mm tolerance
EPS = 0.05

PART_MATERIALS = {"P01": "aluminum_6061_t6", "P02": "steel_304", "P03": "aluminum_6061_t6"}
EXPECTED_DIMS = {
    "P01": {"length": 100.0, "width": 60.0, "height": 8.0},
    "P02": {"length": 80.0, "width": 50.0, "height": 60.0},
    "P03": {"length": 120.0, "width": 120.0, "height": 12.0},
}
EXPECTED_VIEW_SIZES = {  # projected model mm (w, h) from real OCCT HLR projection
    "P01": {"front": (100.0, 8.0), "top": (100.0, 60.0), "right": (60.0, 8.0)},
    "P02": {"front": (80.0, 60.0), "top": (80.0, 50.0), "right": (50.0, 60.0)},
    "P03": {"front": (120.0, 12.0), "top": (120.0, 120.0), "right": (120.0, 12.0)},
}
# Measured on the pre-polish implementation (base commit a6153b2), same P01/P02/P03 fixtures.
BEFORE = {
    "P01": {"scale": 1.0, "scale_label": "1:1", "span_page_ratio": 0.2585, "ink_page_ratio": 0.1191},
    "P02": {"scale": 1.0, "scale_label": "1:1", "span_page_ratio": 0.3164, "ink_page_ratio": 0.1572},
    "P03": {"scale": 0.5, "scale_label": "1:2", "span_page_ratio": 0.1364, "ink_page_ratio": 0.0537},
}
EXPECTED_AFTER_SCALE = {"P01": 1.5, "P02": 1.5, "P03": 1.0}
EXPECTED_AFTER_LABEL = {"P01": "3:2", "P02": "3:2", "P03": "1:1"}


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def drawings(part_runs):
    out = {}
    for name in ("P01", "P02", "P03"):
        step = part_runs[name].build["step_path"]
        out[name] = generate_drawing_svg(
            step,
            part_name=name,
            material_id=PART_MATERIALS[name],
            drawing_number=f"AIS-{name}-001",
            date="2027-01-01",
        )
    return out


@pytest.fixture(scope="module")
def variant_drawings(part_runs, drawings):
    """First-angle for all three parts + iso-less P01 (reuses the built STEPs)."""
    out = {}
    for name in ("P01", "P02", "P03"):
        step = part_runs[name].build["step_path"]
        out[(name, "first")] = generate_drawing_svg(
            step, part_name=name, material_id=PART_MATERIALS[name],
            drawing_number=f"AIS-{name}-001", date="2027-01-01", projection="first",
        )
    p01 = part_runs["P01"].build["step_path"]
    out[("P01", "third_no_iso")] = generate_drawing_svg(
        p01, part_name="P01", material_id="aluminum_6061_t6",
        drawing_number="AIS-P01-001", date="2027-01-01", include_iso=False,
    )
    return out


# --------------------------------------------------------------------------- #
# Independent SVG geometry parsing helpers (no drawing_svg internals reused)
# --------------------------------------------------------------------------- #
def _text_width(text: str, font: float) -> float:
    """Estimator: CJK/full-width 1.0 em, ASCII 0.58 em."""
    return sum(font * (1.0 if ord(ch) > 0x2E80 else 0.58) for ch in str(text))


def _css_props(root: ET.Element) -> dict[str, dict[str, str]]:
    style_el = root.find(f"{SVG_NS}style")
    assert style_el is not None and style_el.text
    props: dict[str, dict[str, str]] = {}
    for cls, body in re.findall(r"\.([A-Za-z0-9_-]+)\s*\{([^}]*)\}", style_el.text):
        decl: dict[str, str] = {}
        for item in body.split(";"):
            if ":" in item:
                k, v = item.split(":", 1)
                decl[k.strip()] = v.strip()
        props[cls] = decl
    return props


def _css_font_sizes(root: ET.Element) -> dict[str, float]:
    return {
        cls: float(decl["font-size"].rstrip("px"))
        for cls, decl in _css_props(root).items()
        if "font-size" in decl
    }


def _parse_root(svg: str) -> ET.Element:
    root = ET.fromstring(svg)
    assert root.tag == f"{SVG_NS}svg"
    return root


def _path_bbox(d: str) -> tuple[float, float, float, float]:
    tokens = d.replace("M", " ").replace("L", " ").split()
    assert len(tokens) % 2 == 0 and tokens
    xs = [float(tokens[i]) for i in range(0, len(tokens), 2)]
    ys = [float(tokens[i]) for i in range(1, len(tokens), 2)]
    return (min(xs), min(ys), max(xs), max(ys))


def _union(rects: list[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
    return (
        min(r[0] for r in rects), min(r[1] for r in rects),
        max(r[2] for r in rects), max(r[3] for r in rects),
    )


def _overlap(a: tuple[float, ...], b: tuple[float, ...], eps: float = EPS) -> bool:
    return a[0] < b[2] - eps and a[2] > b[0] + eps and a[1] < b[3] - eps and a[3] > b[1] + eps


def _font_size(el: ET.Element, css: dict[str, float]) -> float:
    style = el.get("style", "")
    m = re.search(r"font-size:\s*([0-9.]+)px", style)
    if m:
        return float(m.group(1))
    cls = el.get("class", "")
    assert cls in css, f"missing CSS font-size for class {cls!r}"
    return css[cls]


def _text_bbox(el: ET.Element, css: dict[str, float], props: dict[str, dict[str, str]] | None = None) -> tuple[float, float, float, float]:
    """Estimated ink bbox in SVG coordinates (y down) for a <text> element."""
    x = float(el.get("x"))
    y = float(el.get("y"))
    font = _font_size(el, css)
    w = _text_width("".join(el.itertext()), font)
    transform = el.get("transform") or ""
    m = re.search(r"rotate\(-90\s+([0-9.]+)\s+([0-9.]+)\)", transform)
    if m:
        cx, cy = float(m.group(1)), float(m.group(2))
        # rotate(-90): ascent points to -x, baseline advance runs along y
        return (cx - 0.80 * font, cy - w / 2.0, cx + 0.25 * font, cy + w / 2.0)
    assert "rotate" not in transform
    anchor = el.get("text-anchor")
    if anchor is None and props is not None:
        anchor = props.get(el.get("class", ""), {}).get("text-anchor")
    anchor = anchor or "start"
    x0 = x - w / 2.0 if anchor == "middle" else x
    return (x0, y - 0.80 * font, x0 + w, y + 0.25 * font)


def _view_geometry(root: ET.Element, css: dict[str, float], props: dict[str, dict[str, str]] | None = None) -> dict[str, dict]:
    """Real path-coordinate bbox of each view + its label bbox (SVG coords)."""
    out: dict[str, dict] = {}
    for g in root.iter(f"{SVG_NS}g"):
        vid = g.get("id", "")
        if not vid.startswith("view-"):
            continue
        name = vid[len("view-"):]
        paths = list(g.iter(f"{SVG_NS}path"))
        assert paths, name
        rects = [_path_bbox(p.get("d")) for p in paths]
        label_el = next(t for t in g.iter(f"{SVG_NS}text") if t.get("class") == "view-label")
        out[name] = {
            "bbox": _union(rects),
            "label_bbox": _text_bbox(label_el, css, props),
            "label_text": "".join(label_el.itertext()).strip(),
            "path_count": len(paths),
        }
    return out


def _dim_geometry(root: ET.Element, css: dict[str, float], props: dict[str, dict[str, str]] | None = None) -> dict[str, dict]:
    """Parsed primitives and text of each dimension group (SVG coords)."""
    out: dict[str, dict] = {}
    dims_group = next(g for g in root.iter(f"{SVG_NS}g") if g.get("id") == "dimensions")
    for g in dims_group:
        dim_id = g.get("data-dim-id")
        assert dim_id
        prims: list[tuple[float, float, float, float]] = []
        lines: list[tuple[str, float, float, float, float]] = []
        text_el = None
        for child in g:
            tag = child.tag.replace(SVG_NS, "")
            if tag == "line":
                cls = child.get("class")
                x1, y1 = float(child.get("x1")), float(child.get("y1"))
                x2, y2 = float(child.get("x2")), float(child.get("y2"))
                lines.append((cls, x1, y1, x2, y2))
                prims.append((min(x1, x2) - 0.15, min(y1, y2) - 0.15, max(x1, x2) + 0.15, max(y1, y2) + 0.15))
            elif tag == "polygon":
                pts = [tuple(map(float, p.split(","))) for p in child.get("points").split()]
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                prims.append((min(xs), min(ys), max(xs), max(ys)))
            elif tag == "text":
                text_el = child
                prims.append(_text_bbox(child, css, props))
        assert text_el is not None
        out[dim_id] = {
            "prims": prims,
            "lines": lines,
            "text": "".join(text_el.itertext()).strip(),
            "value_attr": float(g.get("data-value-mm")),
        }
    return out


def _title_block_geometry(root: ET.Element, css: dict[str, float]) -> dict:
    g = next(x for x in root.iter(f"{SVG_NS}g") if x.get("id") == "title-block")
    rect_el = next(c for c in g if c.tag == f"{SVG_NS}rect")
    rx, ry = float(rect_el.get("x")), float(rect_el.get("y"))
    rw, rh = float(rect_el.get("width")), float(rect_el.get("height"))
    rec = (rx, ry, rx + rw, ry + rh)
    texts = []
    dividers = []
    for c in g:
        tag = c.tag.replace(SVG_NS, "")
        if tag == "text":
            texts.append({
                "text": "".join(c.itertext()).strip(),
                "cls": c.get("class"),
                "font": _font_size(c, css),
                "bbox": _text_bbox(c, css),
                "x": float(c.get("x")),
            })
        elif tag == "line":
            dividers.append((float(c.get("x1")), float(c.get("y1")), float(c.get("x2")), float(c.get("y2"))))
    return {"rect": rec, "texts": texts, "dividers": dividers}


def _assert_clean_layout(res: dict, *, projection: str = "third", expect_iso: bool = True) -> None:
    """Full independent geometric audit of one generated drawing."""
    svg = res["svg"]
    assert svg.startswith("<?xml") and "NaN" not in svg and ">None<" not in svg
    root = _parse_root(svg)
    assert root.get("width") == "420mm" and root.get("height") == "297mm"
    assert root.get("viewBox") == "0 0 420 297"
    css = _css_font_sizes(root)
    props = _css_props(root)

    views = _view_geometry(root, css, props)
    expected_names = {"front", "top", "right"} | ({"iso"} if expect_iso else set())
    assert set(views) == expected_names
    dims = _dim_geometry(root, css, props)
    assert set(dims) == {"length", "height", "width"}
    tb = _title_block_geometry(root, css)

    # frame inner rect in SVG coords: [10, 410] x [10, 287]
    safe = (FRAME + CHECK_CLEARANCE, FRAME + CHECK_CLEARANCE,
            PAGE_W - FRAME - CHECK_CLEARANCE, PAGE_H - FRAME - CHECK_CLEARANCE)
    assert tb["rect"] == pytest.approx((230.0, 231.0, 410.0, 287.0), abs=1e-6)
    title_forbidden = (tb["rect"][0] - CHECK_CLEARANCE, tb["rect"][1] - CHECK_CLEARANCE, tb["rect"][2], tb["rect"][3])

    items: list[tuple[str, list[tuple[float, float, float, float]]]] = []
    for name, v in views.items():
        items.append(("view:" + name, [v["bbox"]]))
        items.append(("label:" + name, [v["label_bbox"]]))
    for dim_id, d in dims.items():
        items.append(("dim:" + dim_id, d["prims"]))

    for key, rects in items:
        for r in rects:
            assert r[0] >= safe[0] - 0.02 and r[2] <= safe[2] + 0.02, (key, r, "frame-x")
            assert r[1] >= safe[1] - 0.02 and r[3] <= safe[3] + 0.02, (key, r, "frame-y")
            assert not _overlap(r, title_forbidden), (key, r, "title-block zone")

    # pairwise zero overlap across every distinct element/annotation
    for i in range(len(items)):
        ki, ri = items[i]
        for j in range(i + 1, len(items)):
            kj, rj = items[j]
            for a in ri:
                for b in rj:
                    assert not _overlap(a, b), f"overlap {ki} {a} vs {kj} {b}"

    # view metadata bbox matches the actual rendered path coordinates
    vmeta = {v["name"]: v for v in res["views"]}
    for name, v in views.items():
        x0, y0, x1, y1 = vmeta[name]["bbox_sheet_mm"]
        want_svg = (x0, PAGE_H - y1, x1, PAGE_H - y0)
        assert v["bbox"] == pytest.approx(want_svg, abs=0.15), name  # sampled polylines may miss curve extremes by <0.1 mm

    # orthographic arrangement & uniform fixed gaps
    f = views["front"]["bbox"]
    t = views["top"]["bbox"]
    r = views["right"]["bbox"]
    if projection == "third":
        assert t[3] < f[1]  # top view above front (SVG y down)
        assert r[0] > f[2]  # right view right of front
    else:
        assert t[1] > f[3]  # first-angle: top below front
        assert r[2] < f[0]  # first-angle: right left of front
    gap_v = (f[1] - t[3]) if projection == "third" else (t[1] - f[3])
    gap_h = (r[0] - f[2]) if projection == "third" else (f[0] - r[2])
    if projection == "third":
        assert gap_v == pytest.approx(gap_h, abs=0.05)  # uniform view spacing
    assert gap_v > 8.0 and gap_h > 8.0
    if expect_iso:
        iso = views["iso"]["bbox"]
        # isometric view must be fully separated from every orthographic view
        for other in (f, t, r):
            assert (
                iso[2] <= other[0] or iso[0] >= other[2]
                or iso[3] <= other[1] or iso[1] >= other[3]
            ), "iso overlaps an orthographic view"

    # title block: grid, field texts, no clipping / no text collisions, hierarchy
    assert len(tb["dividers"]) == 5  # 4 horizontal row dividers + 1 vertical column divider
    texts = tb["texts"]
    for t_el in texts:
        assert t_el["bbox"][0] >= tb["rect"][0] + 0.5, t_el
        assert t_el["bbox"][2] <= tb["rect"][2] - 0.5, t_el
        assert t_el["bbox"][1] >= tb["rect"][1] + 0.3, t_el
        assert t_el["bbox"][3] <= tb["rect"][3] - 0.3, t_el
    for i in range(len(texts)):
        for j in range(i + 1, len(texts)):
            assert not _overlap(texts[i]["bbox"], texts[j]["bbox"]), (texts[i], texts[j])
    joined = " | ".join(t_el["text"] for t_el in texts)
    for label in ("Front View", "Top View", "Right View"):
        assert any(v["label_text"] == label for v in views.values())
    if expect_iso:
        assert any(v["label_text"] == "Isometric View" for v in views.values())
    assert res["part_name"] in joined
    assert res["drawing_number"] in joined
    assert res["material_name"] in joined
    assert "cm³" in joined
    if res["mass_g"] is not None:
        assert f"{res['mass_g']:.2f} g" in joined
    else:
        assert "N/A (no material_id)" in joined
    assert res["scale_label"] in joined
    assert res["projection_label"] in joined
    assert res["date"] in joined
    assert f"A3 (420×297 mm)" in joined
    by_cls = {}
    for t_el in texts:
        by_cls.setdefault(t_el["cls"], []).append(t_el["font"])
    assert max(by_cls["tb-title"]) > max(by_cls["tb-dno"]) >= max(by_cls["tb-value"]) > max(by_cls["tb-label"])
    assert max(by_cls["tb-value"]) > max(by_cls["tb-label"])


# --------------------------------------------------------------------------- #
# 1) Scale selection & fill-ratio improvement before vs after
# --------------------------------------------------------------------------- #
def test_a3_auto_scale_and_fill_ratio_improved(drawings):
    report = {}
    for name in ("P01", "P02", "P03"):
        res = drawings[name]
        assert res["ok"] is True and res["module"] == "drawing_svg"
        assert res["scale_source"] == "auto"
        assert res["warnings"] == []
        assert res["scale"] == pytest.approx(EXPECTED_AFTER_SCALE[name])
        assert res["scale_label"] == EXPECTED_AFTER_LABEL[name]
        assert res["scale"] > BEFORE[name]["scale"]

        boxes = [v["bbox_sheet_mm"] for v in res["views"]]
        ux0 = min(b[0] for b in boxes)
        uy0 = min(b[1] for b in boxes)
        ux1 = max(b[2] for b in boxes)
        uy1 = max(b[3] for b in boxes)
        span_area = (ux1 - ux0) * (uy1 - uy0)
        ink_area = sum((b[2] - b[0]) * (b[3] - b[1]) for b in boxes)
        page_area = res["page_size_mm"][0] * res["page_size_mm"][1]
        span_ratio = span_area / page_area
        ink_ratio = ink_area / page_area
        report[name] = {
            "scale_before": BEFORE[name]["scale_label"],
            "scale_after": res["scale_label"],
            "span_before_mm": [ux0, uy0, ux1, uy1],
            "span_page_ratio_before": BEFORE[name]["span_page_ratio"],
            "span_page_ratio_after": round(span_ratio, 4),
            "ink_page_ratio_before": BEFORE[name]["ink_page_ratio"],
            "ink_page_ratio_after": round(ink_ratio, 4),
        }
        # clearly fuller sheet: span area >= 1.5x, view ink area >= 2x, linear scale >= 1.5x
        assert span_ratio >= BEFORE[name]["span_page_ratio"] * 1.5, (name, span_ratio)
        assert ink_ratio >= BEFORE[name]["ink_page_ratio"] * 2.0, (name, ink_ratio)
        assert res["scale"] / BEFORE[name]["scale"] >= 1.5 - 1e-9, name
        # projected geometry (model mm) is unchanged by layout polish
        for v in res["views"]:
            if v["name"] in EXPECTED_VIEW_SIZES[name]:
                assert v["projected_bbox_mm"] == pytest.approx(list(EXPECTED_VIEW_SIZES[name][v["name"]]), abs=1e-3)
    # sanity: after values recorded for the report
    assert report["P01"]["scale_before"] == "1:1" and report["P01"]["scale_after"] == "3:2"
    assert report["P03"]["scale_before"] == "1:2" and report["P03"]["scale_after"] == "1:1"


# --------------------------------------------------------------------------- #
# 2) Zero overlap / inside frame / clear of title block (third + first + no-iso)
# --------------------------------------------------------------------------- #
def test_a3_layout_geometry_clean_for_all_parts(drawings):
    for name in ("P01", "P02", "P03"):
        _assert_clean_layout(drawings[name], projection="third", expect_iso=True)


def test_a3_layout_geometry_clean_first_angle_and_no_iso(variant_drawings):
    for name in ("P01", "P02", "P03"):
        res = variant_drawings[(name, "first")]
        assert res["projection"] == "first" and res["warnings"] == []
        _assert_clean_layout(res, projection="first", expect_iso=True)
        # first-angle keeps dimensions attached to the same views with same values
        assert {d["id"]: d["value_mm"] for d in res["dimensions"]} == pytest.approx(EXPECTED_DIMS[name])
    no_iso = variant_drawings[("P01", "third_no_iso")]
    assert [v["name"] for v in no_iso["views"]] == ["front", "top", "right"]
    assert no_iso["warnings"] == []
    assert no_iso["scale"] >= 1.0
    _assert_clean_layout(no_iso, projection="third", expect_iso=False)


# --------------------------------------------------------------------------- #
# 3) Dimension annotations: zero loss / zero error vs pre-polish baseline
# --------------------------------------------------------------------------- #
def test_a3_dimensions_zero_loss_and_attached_to_real_extents(drawings, variant_drawings):
    for res in [drawings[n] for n in ("P01", "P02", "P03")] + [variant_drawings[(n, "first")] for n in ("P01", "P02", "P03")]:
        name = res["part_name"]
        exp = EXPECTED_DIMS[name]
        dims = {d["id"]: d for d in res["dimensions"]}
        assert set(dims) == {"length", "width", "height"}
        assert dims["length"]["view"] == "front" and dims["length"]["orientation"] == "horizontal"
        assert dims["height"]["view"] == "front" and dims["height"]["orientation"] == "vertical"
        assert dims["width"]["view"] == "top" and dims["width"]["orientation"] == "vertical"
        assert dims["length"]["label"] == "总长 L (X)"
        assert dims["height"]["label"] == "总高 H (Z)"
        assert dims["width"]["label"] == "总宽 W (Y)"
        for dim_id, want in exp.items():
            d = dims[dim_id]
            assert d["unit"] == "mm"
            assert d["value_mm"] == pytest.approx(want, abs=1e-6)
            assert float(d["value_text"]) == pytest.approx(want, abs=1e-9)
            assert d["sheet_extent_mm"] == pytest.approx(want * res["scale"], abs=1e-3)

        # SVG text carries the exact same value strings
        root = _parse_root(res["svg"])
        svg_texts = {
            t.get("data-dim-id"): "".join(t.itertext()).strip()
            for t in root.iter(f"{SVG_NS}text") if t.get("data-dim-id")
        }
        assert svg_texts == {k: v["value_text"] for k, v in dims.items()}

        # dimension lines are attached to the actual rendered view extents (SVG coords)
        css = _css_font_sizes(root)
        props = _css_props(root)
        views = _view_geometry(root, css, props)
        dgeo = _dim_geometry(root, css, props)
        f = views["front"]["bbox"]
        t = views["top"]["bbox"]

        def _line(dim_id: str, cls: str) -> tuple[float, float, float, float]:
            matches = [l for l in dgeo[dim_id]["lines"] if l[0] == cls]
            assert len(matches) == 1, (dim_id, cls, matches)
            return matches[0][1:]

        lx1, ly1, lx2, ly2 = _line("length", "dim-line")
        assert (min(lx1, lx2), max(lx1, lx2)) == pytest.approx((f[0], f[2]), abs=0.05)
        assert ly1 == pytest.approx(ly2, abs=1e-6) and ly1 > f[3]  # below front view (SVG y down)

        hx1, hy1, hx2, hy2 = _line("height", "dim-line")
        assert hx1 == pytest.approx(hx2, abs=1e-6) and hx1 < f[0]  # left of front view
        assert (min(hy1, hy2), max(hy1, hy2)) == pytest.approx((f[1], f[3]), abs=0.05)

        wx1, wy1, wx2, wy2 = _line("width", "dim-line")
        assert wx1 == pytest.approx(wx2, abs=1e-6) and wx1 < t[0]  # left of top view
        assert (min(wy1, wy2), max(wy1, wy2)) == pytest.approx((t[1], t[3]), abs=0.05)

        # every dimension group has 2 extension lines + 1 dimension line + 2 arrows + 1 text
        for dim_id, d in dgeo.items():
            classes = [l[0] for l in d["lines"]]
            assert classes.count("dim-line") == 1 and classes.count("dim-ext") == 2, dim_id
            assert d["value_attr"] == pytest.approx(exp[dim_id], abs=1e-4)


# --------------------------------------------------------------------------- #
# 4) Title block: hierarchy, no clipping, long-name shrink, explicit scale drafts
# --------------------------------------------------------------------------- #
def test_a3_title_block_long_name_shrinks_without_clipping(part_runs):
    step = part_runs["P01"].build["step_path"]
    long_name = "超长中文零件名称测试样本超长中文零件名称测试"  # 22 CJK chars: shrinks below 5.2 but stays > drawing-no 4.0
    res = generate_drawing_svg(
        step, part_name=long_name, material_id="aluminum_6061_t6",
        drawing_number="AIS-LONG-NAME-2027-0001", date="2027-01-01",
    )
    assert res["warnings"] == []
    _assert_clean_layout(res, projection="third", expect_iso=True)
    root = _parse_root(res["svg"])
    css = _css_font_sizes(root)
    tb = _title_block_geometry(root, css)
    name_texts = [t for t in tb["texts"] if t["text"] == long_name]
    assert len(name_texts) == 1
    assert name_texts[0]["font"] < 5.2  # shrunk to fit its cell
    assert name_texts[0]["font"] > 4.0  # hierarchy preserved: part name remains larger than drawing number
    assert name_texts[0]["bbox"][2] <= 230.0 + TITLE_W * 0.56 - 0.5  # stays inside left column
    dno = [t for t in tb["texts"] if t["text"] == "AIS-LONG-NAME-2027-0001"]
    assert len(dno) == 1 and dno[0]["bbox"][2] <= 410.0 - 0.5


def test_a3_scale_labels_use_standard_ratio_notation(part_runs):
    step = part_runs["P01"].build["step_path"]
    r_32 = generate_drawing_svg(step, part_name="P01", date="2027-01-01", scale=1.5, include_iso=False)
    assert r_32["scale_label"] == "3:2" and r_32["scale_source"] == "explicit"
    assert r_32["warnings"] == []
    r_23 = generate_drawing_svg(step, part_name="P01", date="2027-01-01", scale=2.0 / 3.0, include_iso=False)
    assert r_23["scale_label"] == "1:1.5" and r_23["scale_source"] == "explicit"
    r_25 = generate_drawing_svg(step, part_name="P01", date="2027-01-01", scale=0.4, include_iso=False)
    assert r_25["scale_label"] == "1:2.5"
    for r in (r_32, r_23, r_25):
        assert r["warnings"] == []
        _assert_clean_layout(r, projection="third", expect_iso=False)
