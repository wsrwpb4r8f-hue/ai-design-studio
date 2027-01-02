"""PDF engineering-drawing intake (C1): honest local capability probing + safe parsing/rendering.

What this module really does
----------------------------
1. Validates the upload (basename-only filename, ``.pdf`` extension, declared
   ``application/pdf`` MIME, size cap, ``%PDF-1.x`` header magic) and a pure-stdlib
   structural pre-scan (``%%EOF``, ``startxref`` offset, ``xref`` table / stream,
   trailer ``/Root``) so a forged ``%PDF-`` prefix around junk bytes is rejected
   before any parser touches it.
2. Rejects active content **before** parsing (JavaScript, ``/Launch``, embedded
   files, external ``/URI`` links, ``/GoToR``, AcroForm/XFA, additional actions …)
   and encrypted PDFs — fail closed; nothing is ever executed or followed.
3. Probes, at call time, which in-process Python PDF libraries exist
   (``pymupdf`` → ``pypdfium2`` for rendering; ``pymupdf`` → ``pypdf`` →
   ``pypdfium2`` for page metadata; ``pymupdf`` → ``pypdf`` for text).  No new
   dependency is installed, no external binary is spawned (no ``pdftoppm``/shell)
   and no network call is ever made.
4. When a renderer exists: renders the selected page(s) to PNG bytes in memory,
   computes SHA-256, and returns a normalized input description (optionally the
   PNG base64).  When no renderer exists: returns ``status="unavailable"`` with
   ``reasons`` (honest degradation) — it never fabricates an image.
5. Never writes uploaded bytes to disk, never returns a server path, never runs
   OCR/VLM and never produces geometry.
"""

from __future__ import annotations

import base64
import importlib
import importlib.metadata
import io
import math
import re
from typing import Any

import numpy as np

from ais.intake.common import (
    normalize_content_type,
    sanitize_filename,
    sha256_hex,
)
from ais.intake.errors import IntakeError
from ais.intake.image_probe import (
    PNG_MAGIC,
    encode_png_rgb,
    parse_png_dimensions,
)

PDF_MEDIA_TYPE = "application/pdf"
PDF_EXTENSION = ".pdf"
DEFAULT_MAX_PDF_BYTES = 10 * 1024 * 1024  # 10 MiB

DEFAULT_PDF_DPI = 150
MIN_PDF_DPI = 72
MAX_PDF_DPI = 300

MAX_PDF_PAGES = 64
MAX_SELECTED_PAGES = 8
MAX_PAGE_SIDE_PT = 7200.0  # 100 in; PDF spec hard limit is 14400 units per side
MAX_PAGE_AREA_PT2 = 25_000_000.0  # ~3x A0 area, guards page bombs
MAX_RENDER_PIXELS_PER_PAGE = 40_000_000  # ~40 MPix per rendered page
MAX_TEXT_CHARS_PER_PAGE = 2000
MAX_TEXT_CHARS_TOTAL = 8000

REASON_RENDERER_NOT_INSTALLED = "pdf_renderer_not_installed"
REASON_PARSER_NOT_INSTALLED = "pdf_parser_not_installed"
REASON_TEXT_EXTRACTOR_NOT_INSTALLED = "pdf_text_extractor_not_installed"
REASON_TEXT_EXTRACTION_FAILED = "pdf_text_extraction_failed"

RENDERER_CANDIDATES = ("pymupdf", "pypdfium2")
PARSER_CANDIDATES = ("pymupdf", "pypdf", "pypdfium2")
TEXT_EXTRACTOR_CANDIDATES = ("pymupdf", "pypdf")

_HEADER_RE = re.compile(rb"^%PDF-(\d\.\d)")
_XREF_STREAM_RE = re.compile(rb"^\d+\s+\d+\s+obj\b")
_ACTIVE_TOKEN_RE = re.compile(
    rb"/(JavaScript|JS|Launch|EmbeddedFile|EmbeddedFiles|RichMedia|XFA|URI|GoToR|GoToE|"
    rb"SubmitForm|ImportData|AA|OpenAction|AcroForm|Movie|Sound)(?![A-Za-z0-9])"
)
_ENCRYPT_RE = re.compile(rb"/Encrypt(?![A-Za-z0-9])")


# --------------------------------------------------------------------------- #
# Optional backend probing (read-only, in-process only)
# --------------------------------------------------------------------------- #
def _dist_version(dist_name: str) -> str | None:
    try:
        return str(importlib.metadata.version(dist_name))
    except Exception:
        return None


def _import_optional(name: str):
    try:
        return importlib.import_module(name)
    except Exception:
        return None


def _import_pymupdf():
    mod = _import_optional("pymupdf")
    if mod is None:
        mod = _import_optional("fitz")
        if mod is not None and not hasattr(mod, "open"):
            mod = None
    return mod


def _probe_pymupdf() -> dict[str, Any] | None:
    mod = _import_pymupdf()
    if mod is None:
        return None
    version = getattr(mod, "__version__", None) or getattr(mod, "VersionBind", None)
    if version is None:
        version = _dist_version("pymupdf")
    return {"name": "pymupdf", "version": str(version) if version is not None else None}


def _probe_pypdfium2() -> dict[str, Any] | None:
    mod = _import_optional("pypdfium2")
    if mod is None:
        return None
    version = getattr(mod, "V_PYPDFIUM2", None) or _dist_version("pypdfium2")
    return {"name": "pypdfium2", "version": str(version) if version is not None else None}


def _probe_pypdf() -> dict[str, Any] | None:
    mod = _import_optional("pypdf")
    if mod is None:
        return None
    version = getattr(mod, "__version__", None) or _dist_version("pypdf")
    return {"name": "pypdf", "version": str(version) if version is not None else None}


def _pdf_limits_document() -> dict[str, Any]:
    return {
        "max_upload_bytes": DEFAULT_MAX_PDF_BYTES,
        "max_pages": MAX_PDF_PAGES,
        "max_selected_pages": MAX_SELECTED_PAGES,
        "max_page_side_pt": MAX_PAGE_SIDE_PT,
        "max_page_area_pt2": MAX_PAGE_AREA_PT2,
        "max_render_pixels_per_page": MAX_RENDER_PIXELS_PER_PAGE,
        "dpi_min": MIN_PDF_DPI,
        "dpi_max": MAX_PDF_DPI,
        "dpi_default": DEFAULT_PDF_DPI,
        "max_text_chars_per_page": MAX_TEXT_CHARS_PER_PAGE,
        "max_text_chars_total": MAX_TEXT_CHARS_TOTAL,
    }


def probe_pdf_capabilities() -> dict[str, Any]:
    """Honestly probe local PDF render/parse/text backends (no install, no network, no subprocess)."""
    pymupdf = _probe_pymupdf()
    pypdfium2 = _probe_pypdfium2()
    pypdf = _probe_pypdf()

    renderer: dict[str, Any] | None = None
    for cand in RENDERER_CANDIDATES:
        if cand == "pymupdf" and pymupdf is not None:
            renderer = pymupdf
            break
        if cand == "pypdfium2" and pypdfium2 is not None:
            renderer = pypdfium2
            break

    parser: dict[str, Any] | None = None
    for cand in PARSER_CANDIDATES:
        if cand == "pymupdf" and pymupdf is not None:
            parser = pymupdf
            break
        if cand == "pypdf" and pypdf is not None:
            parser = pypdf
            break
        if cand == "pypdfium2" and pypdfium2 is not None:
            parser = pypdfium2
            break

    text_extractor: dict[str, Any] | None = None
    for cand in TEXT_EXTRACTOR_CANDIDATES:
        if cand == "pymupdf" and pymupdf is not None:
            text_extractor = pymupdf
            break
        if cand == "pypdf" and pypdf is not None:
            text_extractor = pypdf
            break

    reasons: list[str] = []
    if renderer is None:
        reasons.append(REASON_RENDERER_NOT_INSTALLED)
    if parser is None:
        reasons.append(REASON_PARSER_NOT_INSTALLED)
    if text_extractor is None:
        reasons.append(REASON_TEXT_EXTRACTOR_NOT_INSTALLED)

    return {
        "available": bool(renderer is not None or parser is not None),
        "can_render_png": renderer is not None,
        "can_parse_page_metadata": parser is not None,
        "can_extract_text": text_extractor is not None,
        "renderer": renderer["name"] if renderer else None,
        "renderer_version": renderer["version"] if renderer else None,
        "page_parser": parser["name"] if parser else None,
        "page_parser_version": parser["version"] if parser else None,
        "text_extractor": text_extractor["name"] if text_extractor else None,
        "text_extractor_version": text_extractor["version"] if text_extractor else None,
        "detected_backends": {
            "pymupdf": pymupdf is not None,
            "pypdfium2": pypdfium2 is not None,
            "pypdf": pypdf is not None,
        },
        "renderer_candidates": list(RENDERER_CANDIDATES),
        "parser_candidates": list(PARSER_CANDIDATES),
        "text_extractor_candidates": list(TEXT_EXTRACTOR_CANDIDATES),
        "external_binaries_used": False,
        "reasons": reasons,
        "limits": _pdf_limits_document(),
        "security": {
            "javascript_executed": False,
            "external_links_followed": False,
            "active_content_policy": "reject_before_parse",
            "encrypted_pdf_policy": "reject",
            "subprocess_spawned": False,
            "stored_on_disk": False,
            "ocr_performed": False,
        },
        "notes": [
            "仅用进程内 Python 库（pymupdf / pypdfium2 渲染，pymupdf / pypdf / pypdfium2 解析，pymupdf / pypdf 提取文本层）；"
            "不安装新依赖、不调用 pdftoppm 等外部二进制、不联网。",
            "渲染只是把页面栅格化为 PNG；不执行 JS、不打开外部链接、不做 OCR、不接 VLM、不生成任何几何。",
        ],
    }


# --------------------------------------------------------------------------- #
# Upload validation + pure-stdlib structural pre-scan
# --------------------------------------------------------------------------- #
def validate_pdf_upload(
    filename: Any,
    content_type: Any,
    raw: bytes,
    *,
    max_upload_bytes: int = DEFAULT_MAX_PDF_BYTES,
) -> dict[str, Any]:
    """Validate basename/extension/MIME/size of a PDF upload (header magic is checked by prescan)."""
    name = sanitize_filename(filename)
    dot = name.rfind(".")
    ext = name[dot:].lower() if dot > 0 else ""
    if ext != PDF_EXTENSION:
        raise IntakeError(
            415,
            "UNSUPPORTED_EXTENSION",
            f"extension {ext or '(none)'!r} is not allowed; only .pdf is accepted",
            extension=ext,
        )
    declared = normalize_content_type(content_type)
    if declared != PDF_MEDIA_TYPE:
        raise IntakeError(
            415,
            "UNSUPPORTED_MEDIA_TYPE",
            f"media type {declared!r} is not allowed; only application/pdf is accepted",
            declared_content_type=declared,
        )
    data = bytes(raw)
    if len(data) > int(max_upload_bytes):
        raise IntakeError(
            413,
            "FILE_TOO_LARGE",
            f"uploaded PDF is {len(data)} bytes; max upload is {int(max_upload_bytes)} bytes",
            max_upload_bytes=int(max_upload_bytes),
            received_bytes=len(data),
        )
    if len(data) == 0:
        raise IntakeError(400, "EMPTY_FILE", "uploaded PDF is empty (0 bytes)")
    return {
        "filename": name,
        "extension": ext,
        "content_type": declared,
        "size_bytes": len(data),
        "sha256": sha256_hex(data),
        "magic_verified": False,
        "magic_signature": None,
        "stored_on_disk": False,
        "raw_bytes_retained": False,
    }


def prescan_pdf_bytes(raw: bytes) -> dict[str, Any]:
    """Pure-stdlib structural pre-check: real header magic + EOF + startxref + xref.

    Rejects a forged ``%PDF-`` prefix wrapped around arbitrary bytes (415 magic
    mismatch when the header itself is absent, 422 ``PDF_STRUCTURE_INVALID`` /
    ``PDF_XREF_INVALID`` when the cross-reference structure is missing/broken).
    """
    data = bytes(raw)
    if not data:
        raise IntakeError(400, "EMPTY_FILE", "uploaded PDF is empty (0 bytes)")
    match = _HEADER_RE.match(data[:8])
    if match is None:
        raise IntakeError(
            415,
            "PDF_MAGIC_MISMATCH",
            "file does not start with a %PDF-<major>.<minor> header; not a PDF",
        )
    version = match.group(1).decode("ascii")
    window_start = max(0, len(data) - 2048)
    tail = data[window_start:]
    if b"%%EOF" not in tail:
        raise IntakeError(
            422,
            "PDF_STRUCTURE_INVALID",
            "missing %%EOF marker near the end of the file (truncated or not a real PDF)",
        )
    idx = tail.rfind(b"startxref")
    if idx < 0:
        raise IntakeError(422, "PDF_STRUCTURE_INVALID", "missing startxref after %%EOF")
    after = tail[idx + len(b"startxref") : idx + 64].split()
    if not after or not after[0].isdigit():
        raise IntakeError(422, "PDF_XREF_INVALID", "startxref offset is not an integer")
    offset = int(after[0])
    if offset < 8 or offset >= len(data):
        raise IntakeError(
            422,
            "PDF_XREF_INVALID",
            "startxref offset points outside the file",
            startxref_offset=offset,
            size_bytes=len(data),
        )
    probe = data[offset : offset + 32].lstrip()
    is_table = probe.startswith(b"xref")
    is_stream = bool(_XREF_STREAM_RE.match(probe))
    if not (is_table or is_stream):
        raise IntakeError(
            422,
            "PDF_XREF_INVALID",
            "startxref offset does not point to an xref table or xref stream object",
            startxref_offset=offset,
        )
    if is_table:
        trailer_pos = data.rfind(b"trailer", max(0, offset - 64))
        if trailer_pos < 0 or b"/Root" not in data[trailer_pos : trailer_pos + 512]:
            raise IntakeError(
                422,
                "PDF_STRUCTURE_INVALID",
                "xref trailer is missing a /Root catalog reference",
            )
    return {
        "header_magic_ok": True,
        "pdf_version": version,
        "eof_marker_ok": True,
        "startxref_offset": offset,
        "xref_kind": "table" if is_table else "stream",
    }


def scan_pdf_active_content(raw: bytes) -> list[str]:
    """Return sorted PDF name tokens of active content / external-link actions found in raw bytes."""
    return sorted({m.group(1).decode("ascii") for m in _ACTIVE_TOKEN_RE.finditer(bytes(raw))})


def scan_pdf_encrypted(raw: bytes) -> bool:
    return bool(_ENCRYPT_RE.search(bytes(raw)))


# --------------------------------------------------------------------------- #
# Selection / DPI validation
# --------------------------------------------------------------------------- #
def validate_pdf_dpi(dpi: Any) -> int:
    if isinstance(dpi, bool) or not isinstance(dpi, (int, float)):
        raise IntakeError(422, "INVALID_DPI", f"dpi must be an integer between {MIN_PDF_DPI} and {MAX_PDF_DPI}")
    if isinstance(dpi, float) and not dpi.is_integer():
        raise IntakeError(422, "INVALID_DPI", f"dpi must be an integer between {MIN_PDF_DPI} and {MAX_PDF_DPI}")
    value = int(dpi)
    if value < MIN_PDF_DPI or value > MAX_PDF_DPI:
        raise IntakeError(
            422,
            "INVALID_DPI",
            f"dpi {value} is outside the allowed range {MIN_PDF_DPI}..{MAX_PDF_DPI}",
            dpi=value,
            dpi_min=MIN_PDF_DPI,
            dpi_max=MAX_PDF_DPI,
        )
    return value


_PAGE_PART_RE = re.compile(r"^(\d+)(?:\s*-\s*(\d+))?$")


def parse_page_selection(spec: Any, page_count: int) -> list[int]:
    """Parse ``None``/``""`` (page 1), ``"all"``, or ``"1,3-5"`` into sorted unique 1-based pages."""
    if page_count <= 0:
        raise IntakeError(422, "PDF_PARSE_FAILED", "PDF reports zero pages")
    if spec is None or (isinstance(spec, str) and not spec.strip()):
        return [1]
    if isinstance(spec, bool):
        raise IntakeError(422, "INVALID_PAGE_SELECTION", "page selection must be a string like '1' or '1-3,5'")
    if isinstance(spec, int):
        spec = str(spec)
    if not isinstance(spec, str):
        raise IntakeError(422, "INVALID_PAGE_SELECTION", "page selection must be a string like '1' or '1-3,5'")
    text = spec.strip().lower()
    if text == "all":
        pages = list(range(1, page_count + 1))
    else:
        pages = []
        for part in text.split(","):
            token = part.strip()
            if not token:
                raise IntakeError(422, "INVALID_PAGE_SELECTION", f"empty token in page selection {spec!r}")
            m = _PAGE_PART_RE.match(token)
            if not m:
                raise IntakeError(422, "INVALID_PAGE_SELECTION", f"cannot parse page selection token {token!r}")
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) is not None else start
            if start < 1 or end < start:
                raise IntakeError(422, "INVALID_PAGE_SELECTION", f"invalid page range {token!r}")
            if end > page_count:
                raise IntakeError(
                    422,
                    "PDF_PAGE_OUT_OF_RANGE",
                    f"page {end} is out of range; the PDF has {page_count} page(s)",
                    page=end,
                    page_count=page_count,
                )
            pages.extend(range(start, end + 1))
    # dedupe preserving order
    seen: set[int] = set()
    ordered: list[int] = []
    for p in pages:
        if p not in seen:
            seen.add(p)
            ordered.append(p)
    if len(ordered) > MAX_SELECTED_PAGES:
        raise IntakeError(
            422,
            "TOO_MANY_PAGES_SELECTED",
            f"{len(ordered)} pages selected; at most {MAX_SELECTED_PAGES} pages per request",
            selected_count=len(ordered),
            max_selected_pages=MAX_SELECTED_PAGES,
        )
    return ordered


# --------------------------------------------------------------------------- #
# PDF session (opened lazily per call; in-memory only)
# --------------------------------------------------------------------------- #
class _PdfSession:
    """One opened PDF document backed by whichever local libraries were probed."""

    def __init__(self, raw: bytes, *, renderer: str | None, parser: str | None) -> None:
        self.raw = bytes(raw)
        self.renderer = renderer
        self.parser = parser
        self._pymupdf = None
        self._pypdfium = None
        self._pypdf_reader = None
        try:
            if parser == "pymupdf" or renderer == "pymupdf":
                mod = _import_pymupdf()
                if mod is None:
                    raise IntakeError(422, "PDF_PARSE_FAILED", "pymupdf backend disappeared during the call")
                self._pymupdf = mod.open(stream=self.raw, filetype="pdf")
                if int(getattr(self._pymupdf, "needs_pass", 0) or 0) > 0:
                    raise IntakeError(422, "PDF_ENCRYPTED", "encrypted or password-protected PDFs are not supported")
            if parser == "pypdf":
                mod = _import_optional("pypdf")
                if mod is None:
                    raise IntakeError(422, "PDF_PARSE_FAILED", "pypdf backend disappeared during the call")
                self._pypdf_reader = mod.PdfReader(io.BytesIO(self.raw), strict=False)
                if bool(getattr(self._pypdf_reader, "is_encrypted", False)):
                    raise IntakeError(422, "PDF_ENCRYPTED", "encrypted or password-protected PDFs are not supported")
            if renderer == "pypdfium2" or (parser == "pypdfium2" and self._pymupdf is None and self._pypdf_reader is None):
                mod = _import_optional("pypdfium2")
                if mod is None:
                    raise IntakeError(422, "PDF_PARSE_FAILED", "pypdfium2 backend disappeared during the call")
                self._pypdfium = mod.PdfDocument(self.raw)
        except IntakeError:
            self.close()
            raise
        except Exception as exc:  # parser raised on corrupt input
            self.close()
            raise IntakeError(
                422,
                "PDF_PARSE_FAILED",
                f"PDF could not be opened: {type(exc).__name__}",
                error_type=type(exc).__name__,
            ) from None

    # -- metadata ----------------------------------------------------------
    def page_count(self) -> int:
        if self._pymupdf is not None:
            return int(self._pymupdf.page_count)
        if self._pypdf_reader is not None:
            return len(self._pypdf_reader.pages)
        if self._pypdfium is not None:
            return len(self._pypdfium)
        return 0

    def page_metadata(self) -> list[dict[str, Any]]:
        """Per-page display geometry (post-rotation) in PDF points."""
        out: list[dict[str, Any]] = []
        if self._pymupdf is not None:
            for i in range(int(self._pymupdf.page_count)):
                page = self._pymupdf.load_page(i)
                rect = page.rect
                out.append(
                    {
                        "page": i + 1,
                        "width_pt": round(float(rect.width), 3),
                        "height_pt": round(float(rect.height), 3),
                        "rotation": int(getattr(page, "rotation", 0) or 0) % 360,
                    }
                )
            return out
        if self._pypdf_reader is not None:
            for i, page in enumerate(self._pypdf_reader.pages):
                box = page.mediabox
                w = abs(float(box.width))
                h = abs(float(box.height))
                try:
                    raw_rot = page.get("/Rotate", 0)
                    if hasattr(raw_rot, "get_object"):
                        raw_rot = raw_rot.get_object()
                    rot = int(raw_rot or 0) % 360
                except Exception:
                    rot = 0
                if rot in (90, 270):
                    w, h = h, w
                out.append(
                    {
                        "page": i + 1,
                        "width_pt": round(w, 3),
                        "height_pt": round(h, 3),
                        "rotation": rot,
                    }
                )
            return out
        if self._pypdfium is not None:
            for i in range(len(self._pypdfium)):
                page = self._pypdfium[i]
                w, h = page.get_size()
                out.append(
                    {
                        "page": i + 1,
                        "width_pt": round(float(w), 3),
                        "height_pt": round(float(h), 3),
                        "rotation": int(page.get_rotation() or 0) % 360,
                    }
                )
            return out
        return out

    # -- rendering ---------------------------------------------------------
    def render_page_png(self, page_no: int, dpi: int) -> bytes:
        if self.renderer == "pymupdf" and self._pymupdf is not None:
            page = self._pymupdf.load_page(page_no - 1)
            pix = page.get_pixmap(dpi=int(dpi), alpha=False)
            return bytes(pix.tobytes("png"))
        if self.renderer == "pypdfium2" and self._pypdfium is not None:
            page = self._pypdfium[page_no - 1]
            bitmap = page.render(scale=float(dpi) / 72.0)
            try:
                width = int(bitmap.width)
                height = int(bitmap.height)
                arr = np.asarray(bitmap.to_numpy())
                if arr.ndim == 3 and arr.shape[2] >= 3:
                    rgb = np.ascontiguousarray(arr[:, :, 2::-1][:, :, :3])
                elif arr.ndim == 2:
                    rgb = np.repeat(arr[:, :, None], 3, axis=2)
                else:  # pragma: no cover - defensive against library layout changes
                    raise ValueError("unexpected pypdfium2 bitmap layout")
                return encode_png_rgb(width, height, rgb)
            finally:
                try:
                    bitmap.close()
                except Exception:  # pragma: no cover - defensive
                    pass
        raise IntakeError(503, "PDF_RENDERER_UNAVAILABLE", "no local PDF renderer is available")

    # -- text --------------------------------------------------------------
    def extract_text(self, page_no: int) -> str:
        if self._pymupdf is not None:
            page = self._pymupdf.load_page(page_no - 1)
            return str(page.get_text("text") or "")
        if self._pypdf_reader is not None:
            return str(self._pypdf_reader.pages[page_no - 1].extract_text() or "")
        if self._pypdfium is not None:
            page = self._pypdfium[page_no - 1]
            textpage = page.get_textpage()
            try:
                return str(textpage.get_text_range() or "")
            finally:
                try:
                    textpage.close()
                except Exception:  # pragma: no cover - defensive
                    pass
        return ""

    def close(self) -> None:
        for attr in ("_pymupdf", "_pypdfium"):
            doc = getattr(self, attr, None)
            if doc is not None:
                try:
                    doc.close()
                except Exception:  # pragma: no cover - defensive
                    pass
                setattr(self, attr, None)
        self._pypdf_reader = None


# --------------------------------------------------------------------------- #
# Main intake entry
# --------------------------------------------------------------------------- #
def _extract_text_pages(
    session: _PdfSession, selected: list[int], caps: dict[str, Any]
) -> dict[str, Any]:
    if not caps.get("can_extract_text") or caps.get("text_extractor") is None:
        return {
            "status": "unavailable",
            "extractor": None,
            "pages": [],
            "total_chars": 0,
            "reasons": [REASON_TEXT_EXTRACTOR_NOT_INSTALLED],
            "note": "未安装文本提取器（pymupdf / pypdf）；不执行 OCR。",
        }
    pages_out: list[dict[str, Any]] = []
    total = 0
    failed = False
    for pno in selected:
        if total >= MAX_TEXT_CHARS_TOTAL:
            pages_out.append({"page": pno, "chars": 0, "truncated": True, "text": "", "skipped": True})
            continue
        try:
            text = session.extract_text(pno)
        except Exception:
            failed = True
            continue
        budget = min(MAX_TEXT_CHARS_PER_PAGE, MAX_TEXT_CHARS_TOTAL - total)
        truncated = len(text) > budget
        snippet = text[:budget]
        total += len(snippet)
        pages_out.append(
            {
                "page": pno,
                "chars": len(snippet),
                "truncated": truncated,
                "text": snippet,
                "skipped": False,
            }
        )
    status = "extracted" if pages_out and not failed else ("partial" if pages_out else "unavailable")
    reasons = [REASON_TEXT_EXTRACTION_FAILED] if failed else []
    return {
        "status": status,
        "extractor": caps.get("text_extractor"),
        "pages": pages_out,
        "total_chars": total,
        "reasons": reasons,
        "note": "仅提取 PDF 文本层（矢量图纸常为空）；不执行 OCR，也不对图纸尺寸/标注做语义理解。",
    }


def intake_pdf(
    raw: bytes,
    *,
    filename: Any,
    content_type: Any = PDF_MEDIA_TYPE,
    pages: Any = None,
    dpi: Any = DEFAULT_PDF_DPI,
    include_png: bool = False,
    extract_text: bool = True,
    max_upload_bytes: int = DEFAULT_MAX_PDF_BYTES,
) -> dict[str, Any]:
    """Validate, pre-scan, security-check and (when a renderer exists) rasterize PDF pages.

    Returns a dict whose ``status`` is ``"rendered"`` (PNG bytes produced in memory),
    ``"unavailable"`` (no local renderer/parser — honest degradation with ``reasons``),
    or raises :class:`IntakeError` for any rejected upload.
    """
    data = bytes(raw)
    meta = validate_pdf_upload(filename, content_type, data, max_upload_bytes=max_upload_bytes)
    prescan = prescan_pdf_bytes(data)
    meta["magic_verified"] = True
    meta["magic_signature"] = "%PDF-"
    flags = scan_pdf_active_content(data)
    if flags:
        raise IntakeError(
            422,
            "PDF_ACTIVE_CONTENT_REJECTED",
            "PDF contains active content or external-link actions and is rejected before parsing",
            flags=flags,
        )
    if scan_pdf_encrypted(data):
        raise IntakeError(
            422,
            "PDF_ENCRYPTED",
            "encrypted or password-protected PDFs are not supported",
        )
    dpi_value = validate_pdf_dpi(dpi)
    caps = probe_pdf_capabilities()

    base: dict[str, Any] = {
        "status": "unavailable",
        "file": meta,
        "structure_prescan": prescan,
        "renderer": caps["renderer"],
        "renderer_version": caps["renderer_version"],
        "page_parser": caps["page_parser"],
        "dpi": dpi_value,
        "page_count": None,
        "page_metadata": [],
        "selected_pages": [],
        "pages_rendered": [],
        "normalized_inputs": [],
        "text": {"status": "skipped", "extractor": caps["text_extractor"], "pages": [], "total_chars": 0, "reasons": []},
        "reasons": [],
        "vlm_connected": False,
        "geometry_generated": False,
        "ocr_performed": False,
        "security": {
            "active_content_flags": [],
            "encrypted": False,
            "javascript_executed": False,
            "external_links_followed": False,
            "subprocess_spawned": False,
            "stored_on_disk": False,
        },
        "notes": [
            "PDF 仅做本地解析与页面栅格化（PNG）；不执行 JS、不打开外部链接、不做 OCR、不接 VLM、不生成 3D 几何。",
            "上传字节只在内存中处理，渲染结果以 SHA-256 摘要与（可选）PNG base64 返回，不落盘、不回显服务端路径。",
        ],
    }

    if not caps["can_parse_page_metadata"]:
        base["reasons"] = list(caps["reasons"]) or [REASON_PARSER_NOT_INSTALLED]
        base["notes"].append("本机未安装任何受支持的 PDF 解析/渲染库（pymupdf / pypdfium2 / pypdf），仅完成了纯 stdlib 结构预检。")
        return base

    session = _PdfSession(data, renderer=caps["renderer"] if caps["can_render_png"] else None, parser=caps["page_parser"])
    try:
        page_meta = session.page_metadata()
        page_count = session.page_count()
        if page_count <= 0 or len(page_meta) != page_count:
            raise IntakeError(422, "PDF_PARSE_FAILED", "PDF reports an invalid page tree (zero pages)")
        if page_count > MAX_PDF_PAGES:
            raise IntakeError(
                422,
                "PDF_PAGE_COUNT_EXCEEDED",
                f"PDF has {page_count} pages; at most {MAX_PDF_PAGES} pages are accepted",
                page_count=page_count,
                max_pages=MAX_PDF_PAGES,
            )
        for pm in page_meta:
            w, h = float(pm["width_pt"]), float(pm["height_pt"])
            if w <= 0 or h <= 0:
                raise IntakeError(
                    422,
                    "PDF_PAGE_GEOMETRY_INVALID",
                    f"page {pm['page']} has a non-positive MediaBox ({w} x {h} pt)",
                    page=pm["page"],
                )
            if w > MAX_PAGE_SIDE_PT or h > MAX_PAGE_SIDE_PT or w * h > MAX_PAGE_AREA_PT2:
                raise IntakeError(
                    422,
                    "PDF_PAGE_TOO_LARGE",
                    f"page {pm['page']} is {w} x {h} pt which exceeds the page-size limit",
                    page=pm["page"],
                    width_pt=w,
                    height_pt=h,
                    max_page_side_pt=MAX_PAGE_SIDE_PT,
                    max_page_area_pt2=MAX_PAGE_AREA_PT2,
                )
        selected = parse_page_selection(pages, page_count)
        for pno in selected:
            pm = page_meta[pno - 1]
            est_pixels = int(math.ceil(pm["width_pt"] * dpi_value / 72.0)) * int(
                math.ceil(pm["height_pt"] * dpi_value / 72.0)
            )
            if est_pixels > MAX_RENDER_PIXELS_PER_PAGE:
                raise IntakeError(
                    422,
                    "PDF_RENDER_PIXEL_BUDGET_EXCEEDED",
                    f"page {pno} at {dpi_value} dpi would need ~{est_pixels} pixels (max {MAX_RENDER_PIXELS_PER_PAGE}); lower the dpi or select fewer pages",
                    page=pno,
                    dpi=dpi_value,
                    estimated_pixels=est_pixels,
                    max_render_pixels_per_page=MAX_RENDER_PIXELS_PER_PAGE,
                )

        base["page_count"] = page_count
        base["page_metadata"] = [
            {"page": pm["page"], "width_pt": pm["width_pt"], "height_pt": pm["height_pt"], "rotation": pm["rotation"]}
            for pm in page_meta
        ]
        base["selected_pages"] = selected
        base["text"] = _extract_text_pages(session, selected, caps) if extract_text else {
            "status": "skipped",
            "extractor": caps["text_extractor"],
            "pages": [],
            "total_chars": 0,
            "reasons": ["text_extraction_not_requested"],
        }

        if not caps["can_render_png"] or session.renderer is None:
            base["reasons"] = [REASON_RENDERER_NOT_INSTALLED]
            base["notes"].append(
                "本机没有受支持的 PDF 渲染器（pymupdf / pypdfium2）；已诚实返回 status=unavailable 与页面元数据，未生成任何页面图像。"
            )
            return base

        pages_rendered: list[dict[str, Any]] = []
        normalized: list[dict[str, Any]] = []
        for pno in selected:
            pm = page_meta[pno - 1]
            try:
                png = session.render_page_png(pno, dpi_value)
            except IntakeError:
                raise
            except Exception as exc:
                raise IntakeError(
                    422,
                    "PDF_RENDER_FAILED",
                    f"page {pno} failed to render: {type(exc).__name__}",
                    page=pno,
                    error_type=type(exc).__name__,
                ) from None
            if not png.startswith(PNG_MAGIC):
                raise IntakeError(500, "PDF_RENDER_FAILED", "renderer did not return PNG bytes", page=pno)
            dims = parse_png_dimensions(png)
            if dims is None:
                raise IntakeError(500, "PDF_RENDER_FAILED", "rendered PNG header is unreadable", page=pno)
            width_px, height_px = dims
            if width_px * height_px > MAX_RENDER_PIXELS_PER_PAGE:
                raise IntakeError(
                    422,
                    "PDF_RENDER_PIXEL_BUDGET_EXCEEDED",
                    f"page {pno} rendered to {width_px}x{height_px} px which exceeds the pixel budget",
                    page=pno,
                    width_px=width_px,
                    height_px=height_px,
                )
            digest = sha256_hex(png)
            entry: dict[str, Any] = {
                "page": pno,
                "width_pt": pm["width_pt"],
                "height_pt": pm["height_pt"],
                "rotation": pm["rotation"],
                "width_px": width_px,
                "height_px": height_px,
                "dpi": dpi_value,
                "media_type": "image/png",
                "png_bytes": len(png),
                "sha256": digest,
            }
            if include_png:
                entry["png_base64"] = base64.b64encode(png).decode("ascii")
            pages_rendered.append(entry)
            normalized.append(
                {
                    "kind": "pdf_page_raster",
                    "page": pno,
                    "media_type": "image/png",
                    "width_px": width_px,
                    "height_px": height_px,
                    "sha256": digest,
                    "suggested_role": f"drawing_page_{pno}",
                }
            )

        base["status"] = "rendered"
        base["pages_rendered"] = pages_rendered
        base["normalized_inputs"] = normalized
        base["reasons"] = []
        return base
    finally:
        session.close()


__all__ = [
    "DEFAULT_MAX_PDF_BYTES",
    "DEFAULT_PDF_DPI",
    "MAX_PDF_PAGES",
    "MAX_PAGE_AREA_PT2",
    "MAX_PAGE_SIDE_PT",
    "MAX_RENDER_PIXELS_PER_PAGE",
    "MAX_SELECTED_PAGES",
    "MIN_PDF_DPI",
    "MAX_PDF_DPI",
    "PDF_EXTENSION",
    "PDF_MEDIA_TYPE",
    "REASON_PARSER_NOT_INSTALLED",
    "REASON_RENDERER_NOT_INSTALLED",
    "REASON_TEXT_EXTRACTOR_NOT_INSTALLED",
    "intake_pdf",
    "parse_page_selection",
    "prescan_pdf_bytes",
    "probe_pdf_capabilities",
    "scan_pdf_active_content",
    "scan_pdf_encrypted",
    "validate_pdf_dpi",
    "validate_pdf_upload",
]
