"""Phase 2b — O1 system CJK font probe + title-block TEXT style binding.

O1 strategy (see ``docs/PHASE2B_CJK_FONT_RESEARCH.md`` §5): rely on a CJK
TTF/OTF font that is already installed on the machine (zero repository
bytes). This module:

  * :func:`probe_system_cjk_font` — pure, read-only, mockable probe that walks a
    fixed, cross-platform candidate order (OFL fonts first, then OS-native
    fonts) and reports which font file exists. It never downloads, installs or
    writes anything; a real scan only checks path existence. With
    ``existing_files=`` injected the probe is a pure function of its arguments
    (no filesystem access at all), which keeps unit tests deterministic.
  * :func:`apply_title_block_cjk_style` — registers/updates an ``ezdxf`` text
    style (``AIS_CJK`` when a CJK font was found, ``AIS_ASCII_FALLBACK`` with
    font ``txt`` otherwise), sets ``dxf.font`` to the selected font *file name*
    (DXF cannot embed TTF; only the file name goes into the STYLE table) and
    writes the Chinese title ``TEXT`` entity bound to that style. On fallback
    the title is degraded to an ASCII placeholder and a warning is returned —
    the degraded output is never presented as readable Chinese.

Hard rules baked in here:

  * No SHX big font (``gbcbig.shx`` / ``hztxt.shx`` or any other ``.shx``) is
    ever a candidate: they are not redistributable and ``ezdxf`` cannot render
    big fonts.
  * AC1027 (R2013) or newer is required for native UTF-8 CJK ``TEXT`` (no
    ``\\U+XXXX`` escapes); older documents are rejected instead of silently
    writing escaped text.
  * Nothing is downloaded or installed, ever.
"""

from __future__ import annotations

import fnmatch
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

# --------------------------------------------------------------------------- #
# Public constants
# --------------------------------------------------------------------------- #

DXF_VERSION_MIN = "AC1027"  # R2013: DXF is UTF-8, CJK TEXT stored natively

STYLE_CJK = "AIS_CJK"
STYLE_ASCII_FALLBACK = "AIS_ASCII_FALLBACK"
FALLBACK_FONT_NAME = "txt"  # ezdxf's Latin fallback font (no CJK glyphs)
TITLE_BLOCK_LAYER = "TITLE_BLOCK"
TITLE_HEIGHT = 5.0  # mm, default TEXT height for the Chinese title block line

ASCII_FALLBACK_PLACEHOLDER = "[CJK UNAVAILABLE - ASCII FALLBACK]"
DEFAULT_FALLBACK_WARNING = (
    "No system CJK font is available: the DXF uses style "
    f"'{STYLE_ASCII_FALLBACK}' (font '{FALLBACK_FONT_NAME}') for the title text. "
    "Chinese text would silently fall back to a Latin font and render as tofu "
    "boxes, so an ASCII placeholder was written instead. Install an OFL CJK "
    "font such as Noto Sans SC (NotoSansSC-Regular.ttf) or Source Han Sans CN."
)

_FONT_SUFFIXES = (".ttf", ".ttc", ".otf", ".otc")


# --------------------------------------------------------------------------- #
# Candidate definitions
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FontCandidate:
    """One ordered font candidate: human family label + font file-name patterns."""

    family: str
    filenames: tuple[str, ...]  # glob patterns of the font *file name* (no path)
    license_note: str  # "OFL-1.1" or "system-preinstalled (not redistributed)"


def _cjk_patterns(prefix: str) -> tuple[str, ...]:
    """Regular weight first, then any other weight, TTF/OTF/TTC variants."""
    return (
        f"{prefix}-Regular.ttf",
        f"{prefix}-Regular.otf",
        f"{prefix}-Regular.ttc",
        f"{prefix}-*.ttf",
        f"{prefix}-*.otf",
        f"{prefix}-*.ttc",
    )


# OFL 1.1 fonts are preferred on every platform: freely redistributable,
# documented license, and render in ezdxf/SVG/PDF/PNG (research §2/§3).
_OFL_CANDIDATES: tuple[FontCandidate, ...] = (
    FontCandidate("Noto Sans SC", _cjk_patterns("NotoSansSC"), "OFL-1.1"),
    FontCandidate(
        "Noto Sans CJK SC",
        _cjk_patterns("NotoSansCJKsc") + _cjk_patterns("NotoSansCJKSC"),
        "OFL-1.1",
    ),
    FontCandidate("Source Han Sans CN", _cjk_patterns("SourceHanSansCN"), "OFL-1.1"),
    FontCandidate("Source Han Sans SC", _cjk_patterns("SourceHanSansSC"), "OFL-1.1"),
)

_GENERIC_NOTO_CJK = FontCandidate(
    "Noto Sans CJK",
    (
        "NotoSansCJK-Regular.ttc",
        "NotoSansCJK-*.ttc",
        "NotoSansCJK*-Regular.ttf",  # e.g. NotoSansCJKkr-Regular.ttf (sandbox)
        "NotoSansCJK*-Regular.otf",
        "NotoSansCJK*-Regular.ttc",
    ),
    "OFL-1.1",
)

_LINUX_CANDIDATES: tuple[FontCandidate, ...] = _OFL_CANDIDATES + (
    _GENERIC_NOTO_CJK,
    FontCandidate("WenQuanYi Zen Hei", ("wqy-zenhei.ttc",), "system-preinstalled"),
    FontCandidate("WenQuanYi Micro Hei", ("wqy-microhei.ttc",), "system-preinstalled"),
    FontCandidate(
        "Droid Sans Fallback",
        ("DroidSansFallbackFull.ttf", "DroidSansFallback.ttf"),
        "system-preinstalled",
    ),
    FontCandidate("AR PL UMing CN", ("uming.ttc", "umingcn.ttf"), "system-preinstalled"),
)

_WINDOWS_CANDIDATES: tuple[FontCandidate, ...] = _OFL_CANDIDATES + (
    FontCandidate("Microsoft YaHei", ("msyh.ttc", "msyh.ttf"), "system-preinstalled"),
    FontCandidate("SimHei", ("simhei.ttf",), "system-preinstalled"),
    FontCandidate("SimSun", ("simsun.ttc",), "system-preinstalled"),
    FontCandidate("DengXian", ("Deng.ttf",), "system-preinstalled"),
    _GENERIC_NOTO_CJK,
)

_MACOS_CANDIDATES: tuple[FontCandidate, ...] = _OFL_CANDIDATES + (
    FontCandidate("PingFang SC", ("PingFang.ttc",), "system-preinstalled"),
    FontCandidate("Hiragino Sans GB", ("Hiragino Sans GB.ttc",), "system-preinstalled"),
    FontCandidate(
        "STHeiti",
        ("STHeiti Light.ttc", "STHeiti Medium.ttc", "STHeiti.ttc"),
        "system-preinstalled",
    ),
    FontCandidate("Songti SC", ("Songti.ttc",), "system-preinstalled"),
    _GENERIC_NOTO_CJK,
)

CANDIDATES_BY_PLATFORM: dict[str, tuple[FontCandidate, ...]] = {
    "linux": _LINUX_CANDIDATES,
    "windows": _WINDOWS_CANDIDATES,
    "macos": _MACOS_CANDIDATES,
}

_PLATFORM_ALIASES = {
    "linux": "linux",
    "linux2": "linux",
    "windows": "windows",
    "win32": "windows",
    "cygwin": "windows",
    "msys": "windows",
    "darwin": "macos",
    "macos": "macos",
    "mac": "macos",
    "osx": "macos",
}


# --------------------------------------------------------------------------- #
# Result dataclass
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FontProbeResult:
    """Outcome of :func:`probe_system_cjk_font`.

    ``font_name`` is the DXF STYLE ``font`` value: the font file name (e.g.
    ``NotoSansSC-Regular.ttf``) when a CJK font was found, or ``"txt"`` when the
    ASCII fallback is used. ``font_path`` is the full path (forward slashes)
    the probe matched, or ``None`` on fallback. ``checked_candidates`` lists
    the candidate family labels examined, in the order they were checked
    (the hit, if any, is last).
    """

    found: bool
    font_name: str
    font_path: str | None
    style_name: str
    fallback_used: bool
    checked_candidates: list[str] = field(default_factory=list)
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "font_name": self.font_name,
            "font_path": self.font_path,
            "style_name": self.style_name,
            "fallback_used": self.fallback_used,
            "checked_candidates": list(self.checked_candidates),
            "warning": self.warning,
        }


# --------------------------------------------------------------------------- #
# Path / platform helpers
# --------------------------------------------------------------------------- #


def normalize_platform(platform_name: str | None = None) -> str:
    """Map ``sys.platform``-style names to ``"linux" | "windows" | "macos"``."""
    raw = sys.platform if platform_name is None else platform_name
    key = str(raw).strip().lower()
    if key in _PLATFORM_ALIASES:
        return _PLATFORM_ALIASES[key]
    if key.startswith("linux"):
        return "linux"
    if key.startswith("win"):
        return "windows"
    if key.startswith("darwin"):
        return "macos"
    raise ValueError(
        f"unsupported platform {platform_name!r}; expected linux, windows or macos"
    )


def candidates_for_platform(platform_name: str | None = None) -> tuple[FontCandidate, ...]:
    """Default candidate fallback order for ``platform_name``."""
    return CANDIDATES_BY_PLATFORM[normalize_platform(platform_name)]


def _env_home(env: Mapping[str, str]) -> str:
    home = env.get("HOME") or env.get("USERPROFILE")
    if home:
        return str(home)
    return str(Path.home())


def _norm_path(path: str | os.PathLike[str], *, home: str | None = None) -> str:
    """Normalise to forward slashes, expand a leading ``~``, collapse ``//``."""
    s = str(path).strip().replace("\\", "/")
    if s == "~":
        s = home or str(Path.home())
    elif s.startswith("~/"):
        s = f"{home or str(Path.home())}/{s[2:]}"
    while "//" in s:
        s = s.replace("//", "/")
    if len(s) > 1:
        s = s.rstrip("/")
    return s


def default_search_dirs(
    platform_name: str | None = None, *, env: Mapping[str, str] | None = None
) -> list[str]:
    """Default font directories for the platform (``env`` can be injected)."""
    plat = normalize_platform(platform_name)
    env = dict(os.environ) if env is None else dict(env)
    home = _norm_path(_env_home(env))
    if plat == "windows":
        windir = env.get("WINDIR") or env.get("SystemRoot") or "C:\\Windows"
        local = env.get("LOCALAPPDATA") or f"{home}/AppData/Local"
        dirs = [
            f"{_norm_path(windir)}/Fonts",
            f"{_norm_path(local)}/Microsoft/Windows/Fonts",
        ]
    elif plat == "macos":
        dirs = [
            "/System/Library/Fonts",
            "/System/Library/Fonts/Supplemental",
            "/Library/Fonts",
            f"{home}/Library/Fonts",
        ]
    else:  # linux
        xdg_data = env.get("XDG_DATA_HOME") or f"{home}/.local/share"
        dirs = [
            "/usr/share/fonts",
            "/usr/local/share/fonts",
            f"{home}/.local/share/fonts",
            f"{_norm_path(xdg_data)}/fonts",
            f"{home}/.fonts",
        ]
    # de-duplicate, keep order
    return list(dict.fromkeys(dirs))


def _scan_real_files(
    search_dirs: Sequence[str], home: str
) -> list[str]:
    """Read-only existence scan of font files below ``search_dirs``."""
    found: list[str] = []
    for raw in search_dirs:
        base = Path(_norm_path(raw, home=home)).expanduser()
        try:
            if not base.is_dir():
                continue
            for entry in base.rglob("*"):
                try:
                    if entry.is_file() and entry.name.lower().endswith(_FONT_SUFFIXES):
                        found.append(_norm_path(str(entry), home=home))
                except OSError:  # pragma: no cover - unreadable entry
                    continue
        except OSError:  # pragma: no cover - unreadable directory
            continue
    return found


# --------------------------------------------------------------------------- #
# Probe
# --------------------------------------------------------------------------- #


def probe_system_cjk_font(
    *,
    platform_name: str | None = None,
    search_dirs: Iterable[str | os.PathLike[str]] | None = None,
    existing_files: Iterable[str | os.PathLike[str]] | None = None,
    env: Mapping[str, str] | None = None,
) -> FontProbeResult:
    """Probe for an installed CJK font in the default platform fallback order.

    Args:
        platform_name: ``"linux"``, ``"windows"``, ``"macos"`` (or a
            ``sys.platform`` value); defaults to ``sys.platform``.
        search_dirs: Directories to look in; defaults to
            :func:`default_search_dirs` for the platform. Files below these
            directories (recursively) are matched by font *file name*.
        existing_files: Mock hook — full paths of files that should be
            treated as present. When given, the filesystem is NOT touched at
            all (pure function of the arguments); an empty list simulates "no
            fonts installed". ``None`` performs the real read-only scan.
        env: Environment mapping used for default directory resolution
            (``HOME`` / ``WINDIR`` / ``LOCALAPPDATA`` / ``XDG_DATA_HOME``);
            defaults to ``os.environ``. Ignored when ``search_dirs`` is given.

    Returns:
        :class:`FontProbeResult`. A hit yields ``style_name="AIS_CJK"``,
        ``font_name=<font file name>`` and ``font_path=<matched path>``; no hit
        yields ``found=False``, ``fallback_used=True``,
        ``style_name="AIS_ASCII_FALLBACK"``, ``font_name="txt"`` and a clear
        ``warning``.

    Never downloads or installs anything and never considers SHX big fonts.
    """
    plat = normalize_platform(platform_name)
    candidates = candidates_for_platform(plat)
    env_map = dict(os.environ) if env is None else dict(env)
    home = _norm_path(_env_home(env_map))

    dirs_raw = (
        list(search_dirs) if search_dirs is not None else default_search_dirs(plat, env=env_map)
    )
    dirs = [_norm_path(d, home=home) for d in dirs_raw]

    # Windows and (default) macOS filesystems are case-insensitive.
    casefold = plat in ("windows", "macos")

    if existing_files is not None:
        files_raw = [_norm_path(p, home=home) for p in existing_files]
        # keep only files located under one of the search dirs
        files: list[str] = []
        seen: set[str] = set()
        for f in files_raw:
            key = f.lower() if casefold else f
            if key in seen:
                continue
            for d in dirs:
                dk = d.lower() if casefold else d
                prefix = dk.rstrip("/") + "/"
                if key.startswith(prefix):
                    seen.add(key)
                    files.append(f)
                    break
    else:
        files = _scan_real_files(dirs, home)
        # de-duplicate (overlapping dirs), keep first occurrence
        seen_r: set[str] = set()
        uniq: list[str] = []
        for f in files:
            key = f.lower() if casefold else f
            if key not in seen_r:
                seen_r.add(key)
                uniq.append(f)
        files = uniq

    # Order candidate files by (directory priority, path) for determinism.
    dir_index = {d.lower() if casefold else d: i for i, d in enumerate(dirs)}

    def _dir_rank(path: str) -> tuple[int, str]:
        best = len(dirs)
        key = path.lower() if casefold else path
        for d, idx in dir_index.items():
            if key.startswith(d.rstrip("/") + "/"):
                best = min(best, idx)
        return best, path

    ordered_files = sorted(files, key=_dir_rank)
    base_names = [(p, p.rsplit("/", 1)[-1]) for p in ordered_files]

    checked: list[str] = []
    for cand in candidates:
        checked.append(cand.family)
        for pattern in cand.filenames:
            pat = pattern.lower() if casefold else pattern
            for path, base in base_names:
                b = base.lower() if casefold else base
                if fnmatch.fnmatchcase(b, pat):
                    return FontProbeResult(
                        found=True,
                        font_name=base,
                        font_path=path,
                        style_name=STYLE_CJK,
                        fallback_used=False,
                        checked_candidates=checked,
                        warning=None,
                    )

    warning = (
        f"No system CJK font found on {plat}: checked {len(candidates)} candidate(s) "
        f"({', '.join(c.family for c in candidates)}) in {len(dirs)} search dir(s). "
        f"The DXF will use style '{STYLE_ASCII_FALLBACK}' (font '{FALLBACK_FONT_NAME}'); "
        "Chinese text would silently fall back to a Latin font and render as tofu boxes, "
        "so the title is degraded to an ASCII placeholder. Install an OFL CJK font such as "
        "Noto Sans SC (NotoSansSC-Regular.ttf) or Source Han Sans CN (no SHX big font is used)."
    )
    return FontProbeResult(
        found=False,
        font_name=FALLBACK_FONT_NAME,
        font_path=None,
        style_name=STYLE_ASCII_FALLBACK,
        fallback_used=True,
        checked_candidates=checked,
        warning=warning,
    )


# --------------------------------------------------------------------------- #
# ezdxf style + title TEXT
# --------------------------------------------------------------------------- #


def _ensure_style(doc: Any, style_name: str, font_file: str) -> Any:
    if style_name in doc.styles:
        style = doc.styles.get(style_name)
        style.dxf.font = font_file
    else:
        style = doc.styles.add(style_name, font=font_file)
    # Pure TTF/OTF route: never attach an SHX big font.
    style.dxf.bigfont = ""
    return style


def apply_title_block_cjk_style(
    doc: Any,
    msp: Any,
    *,
    title_zh: str,
    probe_result: FontProbeResult,
    insert_xy: tuple[float, float] = (10.0, 10.0),
    height: float = TITLE_HEIGHT,
) -> dict[str, Any]:
    """Register the probed CJK style in ``doc`` and write the Chinese title TEXT.

    The style named ``probe_result.style_name`` is created or updated in
    ``doc.styles`` with ``dxf.font`` set to the selected font file name and an
    empty big font (no SHX). When a CJK font was found, ``title_zh`` is written
    as a ``TEXT`` entity on layer ``TITLE_BLOCK`` bound to that style. When the
    probe fell back, ``AIS_ASCII_FALLBACK`` (font ``txt``) is bound instead and
    an ASCII placeholder is written — the returned dict carries
    ``fallback_used=True`` and the non-empty ``warning``, never claiming the
    Chinese title is readable.

    Requires DXF AC1027 (R2013) or newer so CJK text is stored as native UTF-8
    (no ``\\U+XXXX`` escapes); older documents raise ``ValueError``.
    """
    version = str(doc.dxfversion)
    if version < DXF_VERSION_MIN:
        raise ValueError(
            f"DXF version {version} cannot store native UTF-8 CJK text; "
            f"AC1027 (R2013) or newer is required (use ezdxf.new('R2013'))"
        )
    if probe_result.found == probe_result.fallback_used:
        raise ValueError(
            "inconsistent probe_result: 'found' and 'fallback_used' must be opposite booleans"
        )
    if not isinstance(title_zh, str) or not title_zh.strip():
        raise ValueError("title_zh must be a non-empty string")

    style_name = probe_result.style_name
    _ensure_style(doc, style_name, probe_result.font_name)

    if TITLE_BLOCK_LAYER not in doc.layers:
        doc.layers.add(TITLE_BLOCK_LAYER, color=7)

    x, y = float(insert_xy[0]), float(insert_xy[1])

    if not probe_result.fallback_used:
        text_value = title_zh
        warning = probe_result.warning
        found = True
    else:
        # Honest degradation: ASCII placeholder only, plus explicit warning.
        text_value = title_zh if title_zh.isascii() else ASCII_FALLBACK_PLACEHOLDER
        warning = probe_result.warning or DEFAULT_FALLBACK_WARNING
        found = False

    text = msp.add_text(
        text_value,
        height=float(height),
        dxfattribs={"layer": TITLE_BLOCK_LAYER, "style": style_name},
    )
    text.set_placement((x, y))

    return {
        "found": found,
        "fallback_used": bool(probe_result.fallback_used),
        "style_name": style_name,
        "font": probe_result.font_name,
        "font_path": probe_result.font_path,
        "text_written": True,
        "text": text_value,
        "requested_title_zh": title_zh,
        "layer": TITLE_BLOCK_LAYER,
        "insert": [x, y],
        "height": float(height),
        "warning": warning,
    }
