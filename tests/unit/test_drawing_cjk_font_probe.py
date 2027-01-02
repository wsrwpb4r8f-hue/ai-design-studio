"""Mock + read-back tests for the O1 system CJK font probe (Phase 2b, #140-1).

Nothing here downloads or installs a font:

* The mock probe tests inject ``existing_files`` / ``search_dirs`` /
  ``platform_name`` so :func:`probe_system_cjk_font` is a pure function of its
  arguments (no filesystem is touched) and the fallback order is exercised for
  Linux, Windows and macOS.
* The DXF tests build an AC1027 document, apply
  :func:`apply_title_block_cjk_style`, save it, and read it back with
  ``ezdxf.readfile()``: STYLE table ``dxf.font``, ``TEXT`` entity ``style`` and
  ``text`` (native UTF-8, no ``\\U+XXXX`` escapes), and the fallback branch.
* One local real read-only probe smoke test asserts the result structure only.
"""

from __future__ import annotations

import pytest

ezdxf = pytest.importorskip("ezdxf")

from ais.drawing.font_probe import (  # noqa: E402
    ASCII_FALLBACK_PLACEHOLDER,
    CANDIDATES_BY_PLATFORM,
    DXF_VERSION_MIN,
    FALLBACK_FONT_NAME,
    STYLE_ASCII_FALLBACK,
    STYLE_CJK,
    TITLE_BLOCK_LAYER,
    FontProbeResult,
    apply_title_block_cjk_style,
    candidates_for_platform,
    default_search_dirs,
    normalize_platform,
    probe_system_cjk_font,
)

OFL_ORDER = [
    "Noto Sans SC",
    "Noto Sans CJK SC",
    "Source Han Sans CN",
    "Source Han Sans SC",
]
TITLE_ZH = "安装板 标题栏 中文测试"
NOTO_SC_FILE = "NotoSansSC-Regular.ttf"


# --------------------------------------------------------------------------- #
# 1. Candidate order per platform
# --------------------------------------------------------------------------- #


def test_default_candidate_order_ofl_prefix_and_platform_native():
    for plat in ("linux", "windows", "macos"):
        families = [c.family for c in candidates_for_platform(plat)]
        assert families[:4] == OFL_ORDER, (plat, families)
    linux_families = [c.family for c in candidates_for_platform("linux")]
    assert "WenQuanYi Zen Hei" in linux_families
    assert "Noto Sans CJK" in linux_families
    win_families = [c.family for c in candidates_for_platform("windows")]
    assert win_families[4] == "Microsoft YaHei"
    assert {"SimHei", "SimSun"} <= set(win_families)
    mac_families = [c.family for c in candidates_for_platform("macos")]
    assert mac_families[4] == "PingFang SC"
    assert {"Hiragino Sans GB", "Songti SC"} <= set(mac_families)


def test_platform_name_aliases_and_unknown():
    assert normalize_platform("linux") == "linux"
    assert normalize_platform(None) in ("linux", "windows", "macos")
    assert normalize_platform("win32") == "windows"
    assert normalize_platform("Windows") == "windows"
    assert normalize_platform("darwin") == "macos"
    assert normalize_platform("macOS") == "macos"
    with pytest.raises(ValueError):
        normalize_platform("plan9")


# --------------------------------------------------------------------------- #
# 2. Mock probe: first choice hit on each platform
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("plat", "font_dir"),
    [
        ("linux", "/usr/share/fonts"),
        ("windows", "C:\\Windows\\Fonts"),
        ("macos", "/Library/Fonts"),
    ],
)
def test_first_choice_hit_all_platforms(plat, font_dir):
    sep = "\\" if plat == "windows" else "/"
    font_file = f"{font_dir}{sep}{NOTO_SC_FILE}"
    res = probe_system_cjk_font(
        platform_name=plat, search_dirs=[font_dir], existing_files=[font_file]
    )
    assert isinstance(res, FontProbeResult)
    assert res.found is True
    assert res.fallback_used is False
    assert res.style_name == STYLE_CJK == "AIS_CJK"
    assert res.font_name == NOTO_SC_FILE
    assert res.font_path is not None and res.font_path.endswith(NOTO_SC_FILE)
    assert res.warning is None
    # "Noto Sans SC" is the first candidate on every platform -> checked once
    assert res.checked_candidates == ["Noto Sans SC"]


@pytest.mark.parametrize(
    ("plat", "font_dir", "filename", "family"),
    [
        ("windows", "C:\\Windows\\Fonts", "msyh.ttc", "Microsoft YaHei"),
        ("windows", "C:\\Windows\\Fonts", "simhei.ttf", "SimHei"),
        ("macos", "/System/Library/Fonts", "PingFang.ttc", "PingFang SC"),
        ("macos", "/System/Library/Fonts", "Songti.ttc", "Songti SC"),
        ("linux", "/usr/share/fonts/truetype/wqy", "wqy-zenhei.ttc", "WenQuanYi Zen Hei"),
        (
            "linux",
            "/usr/share/fonts/pickle-hwp",
            "NotoSansCJKkr-Regular.ttf",
            "Noto Sans CJK",
        ),
    ],
)
def test_platform_native_font_hits_in_order(plat, font_dir, filename, family):
    sep = "\\" if plat == "windows" else "/"
    res = probe_system_cjk_font(
        platform_name=plat,
        search_dirs=[font_dir],
        existing_files=[f"{font_dir}{sep}{filename}"],
    )
    assert res.found is True and res.fallback_used is False
    assert res.font_name == filename
    assert res.style_name == STYLE_CJK
    all_families = [c.family for c in candidates_for_platform(plat)]
    expected_checked = all_families[: all_families.index(family) + 1]
    assert res.checked_candidates == expected_checked
    assert res.checked_candidates[-1] == family


# --------------------------------------------------------------------------- #
# 3. Mock probe: first missing, second hit (strict fallback order)
# --------------------------------------------------------------------------- #


def test_first_choice_missing_hits_second_in_strict_order():
    res = probe_system_cjk_font(
        platform_name="linux",
        search_dirs=["/usr/share/fonts"],
        existing_files=["/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf"],
    )
    assert res.found is True and res.fallback_used is False
    assert res.font_name == "NotoSansCJKsc-Regular.otf"
    assert res.checked_candidates == ["Noto Sans SC", "Noto Sans CJK SC"]


def test_third_and_fourth_choice_order():
    res3 = probe_system_cjk_font(
        platform_name="linux",
        search_dirs=["/opt/fonts"],
        existing_files=["/opt/fonts/SourceHanSansCN-Regular.otf"],
    )
    assert res3.font_name == "SourceHanSansCN-Regular.otf"
    assert res3.checked_candidates == [
        "Noto Sans SC",
        "Noto Sans CJK SC",
        "Source Han Sans CN",
    ]
    res4 = probe_system_cjk_font(
        platform_name="linux",
        search_dirs=["/opt/fonts"],
        existing_files=["/opt/fonts/SourceHanSansSC-Bold.otf"],
    )
    assert res4.font_name == "SourceHanSansSC-Bold.otf"
    assert res4.checked_candidates[-1] == "Source Han Sans SC"
    assert len(res4.checked_candidates) == 4


def test_pattern_prefers_regular_and_dir_priority_wins():
    # Regular weight is chosen over any other weight in the same directory
    res = probe_system_cjk_font(
        platform_name="linux",
        search_dirs=["/usr/share/fonts"],
        existing_files=[
            "/usr/share/fonts/a/NotoSansSC-Bold.ttf",
            "/usr/share/fonts/a/NotoSansSC-Regular.ttf",
        ],
    )
    assert res.font_name == "NotoSansSC-Regular.ttf"
    assert res.font_path == "/usr/share/fonts/a/NotoSansSC-Regular.ttf"

    # Same file name in two search dirs -> the earlier search dir wins
    res2 = probe_system_cjk_font(
        platform_name="linux",
        search_dirs=["/first", "/second"],
        existing_files=["/second/NotoSansSC-Regular.ttf", "/first/NotoSansSC-Regular.ttf"],
    )
    assert res2.font_path == "/first/NotoSansSC-Regular.ttf"


def test_existing_files_outside_search_dirs_are_ignored():
    res = probe_system_cjk_font(
        platform_name="linux",
        search_dirs=["/usr/share/fonts"],
        existing_files=["/home/someone/Downloads/NotoSansSC-Regular.ttf"],
    )
    assert res.found is False and res.fallback_used is True
    assert res.checked_candidates == [c.family for c in candidates_for_platform("linux")]


# --------------------------------------------------------------------------- #
# 4. Mock probe: all missing -> explicit fallback + clear warning
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("plat", ["linux", "windows", "macos"])
def test_all_missing_falls_back_with_clear_warning(plat):
    res = probe_system_cjk_font(platform_name=plat, existing_files=[])
    assert res.found is False
    assert res.fallback_used is True
    assert res.font_name == FALLBACK_FONT_NAME == "txt"
    assert res.font_path is None
    assert res.style_name == STYLE_ASCII_FALLBACK == "AIS_ASCII_FALLBACK"
    assert res.warning is not None and len(res.warning) > 20
    assert "tofu" in res.warning.lower()
    assert "Noto Sans SC" in res.warning
    assert "ASCII" in res.warning
    assert "No system CJK font found" in res.warning
    assert res.checked_candidates == [c.family for c in candidates_for_platform(plat)]


# --------------------------------------------------------------------------- #
# 5. No SHX big fonts anywhere in the candidate sets
# --------------------------------------------------------------------------- #


def test_candidates_exclude_shx_big_fonts():
    banned = ("gbcbig", "hztxt", "chineset", "bigfont", "simplex", "txt.shx")
    seen = 0
    for plat, candidates in CANDIDATES_BY_PLATFORM.items():
        assert candidates, plat
        for cand in candidates:
            seen += 1
            assert cand.filenames, cand
            for pattern in cand.filenames:
                low = pattern.lower()
                assert not low.endswith(".shx"), (plat, cand.family, pattern)
                assert ".shx" not in low, (plat, cand.family, pattern)
                assert not any(b in low for b in banned), (plat, cand.family, pattern)
    assert seen >= 3 * 5  # OFL + native candidates on all three platforms
    # probing never reports an SHX candidate as checked, even on fallback
    res = probe_system_cjk_font(platform_name="windows", existing_files=[])
    assert all(".shx" not in c.lower() for c in res.checked_candidates)


# --------------------------------------------------------------------------- #
# 6. Mock purity + env-driven default dirs
# --------------------------------------------------------------------------- #


def test_mock_probe_never_touches_filesystem():
    # A path on a drive that does not exist on this Linux host still "hits",
    # proving existing_files is served from the injected list only.
    res = probe_system_cjk_font(
        platform_name="windows",
        search_dirs=["Z:\\Nowhere\\Fonts"],
        existing_files=["Z:\\Nowhere\\Fonts\\msyh.ttc"],
    )
    assert res.found is True
    assert res.font_name == "msyh.ttc"
    assert res.font_path == "Z:/Nowhere/Fonts/msyh.ttc"


def test_default_search_dirs_use_injected_env():
    win = default_search_dirs(
        "windows", env={"WINDIR": "D:\\Win", "LOCALAPPDATA": "D:\\U\\AppData\\Local"}
    )
    assert win == ["D:/Win/Fonts", "D:/U/AppData/Local/Microsoft/Windows/Fonts"]

    mac = default_search_dirs("macos", env={"HOME": "/Users/bao"})
    assert mac == [
        "/System/Library/Fonts",
        "/System/Library/Fonts/Supplemental",
        "/Library/Fonts",
        "/Users/bao/Library/Fonts",
    ]

    lin = default_search_dirs("linux", env={"HOME": "/home/testuser", "XDG_DATA_HOME": "/data/xdg"})
    assert "/usr/share/fonts" in lin
    assert "/data/xdg/fonts" in lin
    assert "/home/testuser/.fonts" in lin
    assert len(lin) == len(set(lin))


# --------------------------------------------------------------------------- #
# 7. apply_title_block_cjk_style + ezdxf.readfile() round-trip (found branch)
# --------------------------------------------------------------------------- #


def _probe_found() -> FontProbeResult:
    res = probe_system_cjk_font(
        platform_name="linux",
        search_dirs=["/usr/share/fonts"],
        existing_files=[f"/usr/share/fonts/truetype/noto/{NOTO_SC_FILE}"],
    )
    assert res.found and not res.fallback_used
    return res


def _probe_fallback() -> FontProbeResult:
    res = probe_system_cjk_font(platform_name="linux", existing_files=[])
    assert res.fallback_used and not res.found
    return res


def test_apply_title_text_ac1027_readback(tmp_path):
    doc = ezdxf.new("R2013")
    assert doc.dxfversion == "AC1027" == DXF_VERSION_MIN
    msp = doc.modelspace()

    info = apply_title_block_cjk_style(
        doc, msp, title_zh=TITLE_ZH, probe_result=_probe_found(), insert_xy=(10.0, 20.0)
    )
    assert info["found"] is True
    assert info["fallback_used"] is False
    assert info["style_name"] == STYLE_CJK
    assert info["font"] == NOTO_SC_FILE
    assert info["text"] == TITLE_ZH
    assert info["warning"] is None
    assert info["insert"] == [10.0, 20.0]

    path = tmp_path / "cjk_title.dxf"
    doc.saveas(path)

    # native UTF-8 bytes, zero \U+XXXX escapes in the AC1027 file
    raw = path.read_bytes()
    assert TITLE_ZH.encode("utf-8") in raw
    assert b"\\U+" not in raw

    read = ezdxf.readfile(path)
    assert read.dxfversion == "AC1027"

    # STYLE table: AIS_CJK exists and dxf.font is the probed font file name
    assert STYLE_CJK in read.styles
    style = read.styles.get(STYLE_CJK)
    assert style.dxf.font == NOTO_SC_FILE
    assert style.dxf.get("bigfont", "") in ("", None)  # pure TTF route, no SHX

    # TEXT entity: real entity, bound to the style, Chinese text untouched
    msp2 = read.modelspace()
    texts = list(msp2.query("TEXT"))
    assert len(texts) == 1
    ent = texts[0]
    assert ent.dxf.style == STYLE_CJK
    assert ent.dxf.text == TITLE_ZH
    assert ent.dxf.layer == TITLE_BLOCK_LAYER
    assert tuple(ent.dxf.insert)[:2] == pytest.approx((10.0, 20.0))
    assert ent.dxf.height == pytest.approx(5.0)


def test_apply_updates_existing_style_and_creates_layer(tmp_path):
    doc = ezdxf.new("R2013")
    doc.styles.add(STYLE_CJK, font="txt")  # stale style from an older export
    msp = doc.modelspace()

    info = apply_title_block_cjk_style(doc, msp, title_zh=TITLE_ZH, probe_result=_probe_found())
    assert info["style_name"] == STYLE_CJK

    path = tmp_path / "updated.dxf"
    doc.saveas(path)
    read = ezdxf.readfile(path)
    assert read.styles.get(STYLE_CJK).dxf.font == NOTO_SC_FILE
    assert TITLE_BLOCK_LAYER in read.layers
    ent = list(read.modelspace().query("TEXT"))[0]
    assert ent.dxf.style == STYLE_CJK and ent.dxf.text == TITLE_ZH


def test_apply_rejects_pre_ac1027_document():
    old = ezdxf.new("R2000")
    assert old.dxfversion < "AC1027"
    with pytest.raises(ValueError, match="AC1027"):
        apply_title_block_cjk_style(
            old, old.modelspace(), title_zh=TITLE_ZH, probe_result=_probe_found()
        )


def test_apply_rejects_inconsistent_probe_result():
    doc = ezdxf.new("R2013")
    bad = FontProbeResult(
        found=True,
        font_name=NOTO_SC_FILE,
        font_path=None,
        style_name=STYLE_CJK,
        fallback_used=True,  # contradictory: both True
        checked_candidates=["Noto Sans SC"],
        warning=None,
    )
    with pytest.raises(ValueError, match="inconsistent"):
        apply_title_block_cjk_style(doc, doc.modelspace(), title_zh=TITLE_ZH, probe_result=bad)


# --------------------------------------------------------------------------- #
# 8. apply_title_block_cjk_style + ezdxf.readfile() round-trip (fallback)
# --------------------------------------------------------------------------- #


def test_apply_fallback_roundtrip_ascii_placeholder(tmp_path):
    doc = ezdxf.new("R2013")
    msp = doc.modelspace()

    info = apply_title_block_cjk_style(
        doc, msp, title_zh=TITLE_ZH, probe_result=_probe_fallback(), insert_xy=(12.0, 34.0)
    )
    assert info["found"] is False
    assert info["fallback_used"] is True
    assert info["style_name"] == STYLE_ASCII_FALLBACK
    assert info["font"] == "txt"
    assert info["text"] == ASCII_FALLBACK_PLACEHOLDER
    assert info["text"].isascii()
    assert info["text"] != TITLE_ZH
    assert info["requested_title_zh"] == TITLE_ZH
    assert info["warning"] is not None and len(info["warning"]) > 20
    assert "tofu" in info["warning"].lower()

    path = tmp_path / "fallback_title.dxf"
    doc.saveas(path)
    raw = path.read_bytes()
    assert TITLE_ZH.encode("utf-8") not in raw  # no Chinese written on fallback
    assert ASCII_FALLBACK_PLACEHOLDER.encode("ascii") in raw

    read = ezdxf.readfile(path)
    assert read.dxfversion == "AC1027"
    assert STYLE_ASCII_FALLBACK in read.styles
    assert read.styles.get(STYLE_ASCII_FALLBACK).dxf.font == "txt"

    texts = list(read.modelspace().query("TEXT"))
    assert len(texts) == 1
    ent = texts[0]
    assert ent.dxf.style == STYLE_ASCII_FALLBACK == "AIS_ASCII_FALLBACK"
    assert ent.dxf.text == ASCII_FALLBACK_PLACEHOLDER
    assert ent.dxf.text.isascii()
    assert ent.dxf.layer == TITLE_BLOCK_LAYER
    assert tuple(ent.dxf.insert)[:2] == pytest.approx((12.0, 34.0))

    # the style record's bigfont is empty / absent -> no SHX big font
    assert read.styles.get(STYLE_ASCII_FALLBACK).dxf.get("bigfont", "") in ("", None)


def test_apply_fallback_keeps_ascii_title_and_default_warning(tmp_path):
    doc = ezdxf.new("R2013")
    manual = FontProbeResult(
        found=False,
        font_name="txt",
        font_path=None,
        style_name=STYLE_ASCII_FALLBACK,
        fallback_used=True,
        checked_candidates=[],
        warning=None,  # caller omitted the warning -> function supplies one
    )
    info = apply_title_block_cjk_style(
        doc, doc.modelspace(), title_zh="MOUNTING PLATE", probe_result=manual
    )
    assert info["fallback_used"] is True
    assert info["text"] == "MOUNTING PLATE"
    assert info["warning"] and "ASCII" in info["warning"]

    path = tmp_path / "fallback_ascii.dxf"
    doc.saveas(path)
    read = ezdxf.readfile(path)
    ent = list(read.modelspace().query("TEXT"))[0]
    assert ent.dxf.style == STYLE_ASCII_FALLBACK
    assert ent.dxf.text == "MOUNTING PLATE"


# --------------------------------------------------------------------------- #
# 9. Local real read-only probe smoke (no hard expectation of a specific font)
# --------------------------------------------------------------------------- #


def test_local_real_probe_smoke():
    res = probe_system_cjk_font()  # real read-only scan of this host
    assert isinstance(res, FontProbeResult)
    assert isinstance(res.found, bool)
    assert res.fallback_used is (not res.found)
    assert isinstance(res.checked_candidates, list) and res.checked_candidates
    assert all(".shx" not in c.lower() for c in res.checked_candidates)

    if res.found:
        assert res.style_name == STYLE_CJK
        assert res.warning is None
        assert res.font_path is not None
        assert res.font_name and res.font_name.lower().endswith((".ttf", ".ttc", ".otf", ".otc"))
        assert res.font_path.endswith(res.font_name)
    else:
        assert res.style_name == STYLE_ASCII_FALLBACK
        assert res.font_name == "txt"
        assert res.font_path is None
        assert res.warning
