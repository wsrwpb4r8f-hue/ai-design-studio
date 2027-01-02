"""Zero-dependency image header probing + pixel statistics for C1 multimodal intake.

Design rules
------------
* **Never guess**: dimensions come from the real file header (PNG IHDR, JPEG SOF,
  WebP VP8/VP8L/VP8X); a header that cannot be read is reported as ``None``.
* **No new hard dependency**: PNG pixels can be decoded with a small pure-stdlib
  decoder (8-bit, non-interlaced, gray/RGB/GA/RGBA/palette).  Pillow, when it
  happens to be installed, is used as a faster/ broader decoder (it can also
  decode JPEG/WebP); when it is absent, JPEG/WebP pixel analysis is honestly
  reported as unavailable instead of faking numbers.
* **No I/O, no network, no temp files**: all functions operate on the uploaded
  bytes already in memory.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import io
import struct
import zlib
from typing import Any

import numpy as np

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
RIFF_TAG = b"RIFF"
WEBP_TAG = b"WEBP"

SUPPORTED_IMAGE_MIME_TYPES: tuple[str, ...] = ("image/png", "image/jpeg", "image/webp")

# Hard cap applied inside the pure-stdlib PNG decoder (defensive, independent of
# the intake-level pixel budget checks).
_STDLIB_PNG_MAX_PIXELS = 40_000_000


# --------------------------------------------------------------------------- #
# Optional backend probing
# --------------------------------------------------------------------------- #
def _dist_version(dist_name: str) -> str | None:
    try:
        return str(importlib.metadata.version(dist_name))
    except Exception:
        return None


def _import_pillow():
    try:
        return importlib.import_module("PIL.Image")
    except Exception:
        return None


def probe_pillow() -> dict[str, Any] | None:
    """Return ``{"version": ...}`` when Pillow is importable, else ``None`` (read-only probe)."""
    image_mod = _import_pillow()
    if image_mod is None:
        return None
    version = None
    try:
        pil_pkg = importlib.import_module("PIL")
        version = getattr(pil_pkg, "__version__", None)
    except Exception:  # pragma: no cover - defensive
        version = None
    if version is None:
        version = _dist_version("pillow")
    return {"version": str(version) if version is not None else None}


def probe_image_backends() -> dict[str, Any]:
    """Honest description of which pixel-analysis backends exist in this process."""
    pil = probe_pillow()
    decodable = ["image/png"]
    reasons: list[str] = []
    if pil is not None:
        decodable += ["image/jpeg", "image/webp"]
    else:
        reasons.append("jpeg_webp_pixel_analysis_requires_pillow")
    return {
        "pillow_installed": pil is not None,
        "pillow_version": pil["version"] if pil else None,
        "stdlib_png_decoder": True,
        "numpy_version": getattr(np, "__version__", None),
        "pixel_analysis_available": True,
        "pixel_analysis_backend": "pillow" if pil is not None else "stdlib_png",
        "decodable_mime_types": decodable,
        "reasons": reasons,
        "notes": [
            "PNG 像素分析始终可用（纯 stdlib 解码器，8-bit 非隔行）；JPEG/WebP 像素分析需要 Pillow，"
            "未安装时只做文件头尺寸/格式校验并诚实标注 sharpness_not_evaluated。",
            "清晰度为启发式估计（拉普拉斯方差），不是绝对清晰度判定。",
        ],
    }


# --------------------------------------------------------------------------- #
# Magic sniff + header dimension parsing (pure stdlib)
# --------------------------------------------------------------------------- #
def sniff_image_mime(raw: bytes) -> str | None:
    """Return the raster MIME type from the real magic bytes, or ``None``."""
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        return None
    data = bytes(raw)
    if data.startswith(PNG_MAGIC):
        return "image/png"
    if data.startswith(JPEG_MAGIC):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == RIFF_TAG and data[8:12] == WEBP_TAG:
        return "image/webp"
    return None


def parse_png_dimensions(raw: bytes) -> tuple[int, int] | None:
    if len(raw) < 24 or not raw.startswith(PNG_MAGIC) or raw[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", raw[16:24])
    if width <= 0 or height <= 0:
        return None
    return int(width), int(height)


_JPEG_SOF_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)
_JPEG_STANDALONE_MARKERS = frozenset({0xD8, 0xD9}) | frozenset(range(0xD0, 0xD8))


def parse_jpeg_dimensions(raw: bytes) -> tuple[int, int] | None:
    """Walk JPEG marker segments up to the first SOFn frame header (pure stdlib)."""
    if len(raw) < 4 or not raw.startswith(JPEG_MAGIC):
        return None
    i = 2
    n = len(raw)
    while i + 1 < n:
        if raw[i] != 0xFF:
            return None
        while i < n and raw[i] == 0xFF:
            i += 1
        if i >= n:
            return None
        marker = raw[i]
        i += 1
        if marker in _JPEG_STANDALONE_MARKERS:
            continue
        if marker == 0x01:  # TEM, no length field
            continue
        if i + 2 > n:
            return None
        seg_len = struct.unpack(">H", raw[i : i + 2])[0]
        if seg_len < 2:
            return None
        if marker in _JPEG_SOF_MARKERS:
            if i + 7 > n:
                return None
            height, width = struct.unpack(">HH", raw[i + 3 : i + 7])
            if width <= 0 or height <= 0:
                return None
            return int(width), int(height)
        if marker == 0xDA:  # start of scan before any SOF -> malformed
            return None
        i += seg_len
    return None


def parse_webp_dimensions(raw: bytes) -> tuple[int, int] | None:
    if len(raw) < 30 or raw[:4] != RIFF_TAG or raw[8:12] != WEBP_TAG:
        return None
    chunk = raw[12:16]
    if chunk == b"VP8 ":
        if raw[23:26] != b"\x9d\x01\x2a":
            return None
        width, height = struct.unpack("<HH", raw[26:30])
        width &= 0x3FFF
        height &= 0x3FFF
        if width <= 0 or height <= 0:
            return None
        return int(width), int(height)
    if chunk == b"VP8L":
        if raw[20] != 0x2F:
            return None
        bits = int.from_bytes(raw[21:25], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return int(width), int(height)
    if chunk == b"VP8X":
        width = 1 + int.from_bytes(raw[24:27], "little")
        height = 1 + int.from_bytes(raw[27:30], "little")
        return int(width), int(height)
    return None


def parse_image_dimensions(raw: bytes, mime: str | None = None) -> tuple[int, int] | None:
    """Return ``(width_px, height_px)`` from the real header, or ``None`` if unreadable."""
    data = bytes(raw)
    kind = mime or sniff_image_mime(data)
    if kind == "image/png":
        return parse_png_dimensions(data)
    if kind == "image/jpeg":
        return parse_jpeg_dimensions(data)
    if kind == "image/webp":
        return parse_webp_dimensions(data)
    return None


# --------------------------------------------------------------------------- #
# PNG encoder (pure stdlib) — used to serialize pypdfium2 bitmaps without Pillow
# --------------------------------------------------------------------------- #
def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def encode_png_rgb(width: int, height: int, rgb: np.ndarray) -> bytes:
    """Encode an ``(height, width, 3)`` uint8 array as a deterministic 8-bit RGB PNG."""
    arr = np.ascontiguousarray(rgb, dtype=np.uint8)
    if arr.ndim != 3 or arr.shape != (height, width, 3):
        raise ValueError(f"expected rgb array of shape ({height}, {width}, 3), got {arr.shape}")
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type 0 (None)
        raw.extend(arr[y].tobytes())
    ihdr = struct.pack(">IIBBBBB", int(width), int(height), 8, 2, 0, 0, 0)
    return (
        PNG_MAGIC
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + _png_chunk(b"IEND", b"")
    )


# --------------------------------------------------------------------------- #
# PNG decoder (pure stdlib, 8-bit non-interlaced) -> RGB uint8 array
# --------------------------------------------------------------------------- #
class PngDecodeError(ValueError):
    """Raised when the pure-stdlib PNG decoder cannot decode the payload."""


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png_rgb(raw: bytes) -> tuple[int, int, np.ndarray]:
    """Decode a non-interlaced 8-bit PNG to an RGB uint8 array ``(h, w, 3)``.

    Supports color types 0 (gray), 2 (RGB), 3 (palette, 8-bit indices), 4 (gray+alpha)
    and 6 (RGBA).  Anything else raises :class:`PngDecodeError` (Pillow, when installed,
    handles those variants).
    """
    if not raw.startswith(PNG_MAGIC):
        raise PngDecodeError("not a PNG (bad magic)")
    pos = 8
    n = len(raw)
    ihdr: tuple[int, int, int, int, int] | None = None
    plte: bytes | None = None
    idat = bytearray()
    while pos + 8 <= n:
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        ctype = raw[pos + 4 : pos + 8]
        start = pos + 8
        end = start + length
        if end + 4 > n:
            raise PngDecodeError("truncated PNG chunk")
        data = raw[start:end]
        if ctype == b"IHDR":
            if length != 13:
                raise PngDecodeError("bad IHDR length")
            ihdr = struct.unpack(">IIBBBBB", data)
        elif ctype == b"PLTE":
            plte = data
        elif ctype == b"IDAT":
            idat += data
        elif ctype == b"IEND":
            break
        pos = end + 4
    if ihdr is None or not idat:
        raise PngDecodeError("missing IHDR or IDAT")
    width, height, bit_depth, color_type, compression, filter_method, interlace = ihdr
    if compression != 0 or filter_method != 0:
        raise PngDecodeError("unsupported PNG compression/filter method")
    if bit_depth != 8:
        raise PngDecodeError(f"unsupported bit depth {bit_depth} (stdlib decoder supports 8-bit only)")
    if interlace != 0:
        raise PngDecodeError("interlaced PNG is not supported by the stdlib decoder")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type)
    if channels is None:
        raise PngDecodeError(f"unsupported color type {color_type}")
    if width <= 0 or height <= 0 or width * height > _STDLIB_PNG_MAX_PIXELS:
        raise PngDecodeError("invalid or oversized PNG dimensions")
    try:
        scan = zlib.decompress(bytes(idat))
    except zlib.error as exc:
        raise PngDecodeError(f"zlib decompression failed: {exc}") from None
    stride = width * channels
    expected = (stride + 1) * height
    if len(scan) < expected:
        raise PngDecodeError("truncated PNG image data")
    prev = bytearray(stride)
    rows: list[bytes] = []
    p = 0
    for _ in range(height):
        ftype = scan[p]
        p += 1
        line = bytearray(scan[p : p + stride])
        p += stride
        if ftype == 0:
            pass
        elif ftype == 1:
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                b = prev[i]
                c = prev[i - channels] if i >= channels else 0
                line[i] = (line[i] + _paeth(a, b, c)) & 0xFF
        else:
            raise PngDecodeError(f"unknown PNG filter type {ftype}")
        rows.append(bytes(line))
        prev = line
    arr = np.frombuffer(b"".join(rows), dtype=np.uint8).reshape(height, width, channels)
    if color_type == 2:
        return width, height, arr.copy()
    if color_type == 6:
        return width, height, arr[:, :, :3].copy()
    if color_type == 4:
        gray = arr[:, :, 0].astype(np.uint16)
        alpha = arr[:, :, 1].astype(np.uint16)
        comp = ((gray * alpha + 255 * (255 - alpha)) // 255).astype(np.uint8)
        return width, height, np.repeat(comp[:, :, None], 3, axis=2)
    if color_type == 0:
        return width, height, np.repeat(arr, 3, axis=2)
    # color_type == 3 (palette)
    if plte is None or len(plte) % 3 != 0:
        raise PngDecodeError("palette PNG without valid PLTE")
    palette = np.frombuffer(plte, dtype=np.uint8).reshape(-1, 3)
    idx = arr[:, :, 0].astype(np.int32)
    if int(idx.max()) >= len(palette):
        raise PngDecodeError("palette index out of range")
    return width, height, palette[idx].copy()


def _rgb_to_luma(rgb: np.ndarray) -> np.ndarray:
    rgb_f = rgb.astype(np.float32)
    return (0.299 * rgb_f[:, :, 0] + 0.587 * rgb_f[:, :, 1] + 0.114 * rgb_f[:, :, 2]).astype(np.float32)


# --------------------------------------------------------------------------- #
# Luma decoding (Pillow when available, stdlib PNG fallback) + statistics
# --------------------------------------------------------------------------- #
def decode_luma(raw: bytes, mime: str | None = None, *, backend: str = "auto") -> tuple[np.ndarray | None, dict[str, Any]]:
    """Decode image bytes to a float32 luma array in ``[0, 255]``.

    Returns ``(luma, info)``.  ``luma`` is ``None`` when the image cannot be decoded
    with the allowed backend; ``info`` always carries ``status`` and ``backend`` plus
    a machine-readable ``reason`` on failure.  ``backend`` selects ``"auto"``
    (Pillow if installed, else stdlib PNG), ``"pillow"`` or ``"stdlib_png"``.
    """
    data = bytes(raw)
    kind = mime or sniff_image_mime(data)
    if kind not in SUPPORTED_IMAGE_MIME_TYPES:
        return None, {"status": "unavailable", "backend": None, "reason": "unsupported_image_format"}
    if backend not in ("auto", "pillow", "stdlib_png"):
        raise ValueError(f"unknown backend {backend!r}")
    if backend in ("auto", "pillow"):
        image_mod = _import_pillow()
        if image_mod is not None:
            try:
                with image_mod.open(io.BytesIO(data)) as img:
                    img.load()
                    width, height = img.size
                    gray = np.asarray(img.convert("L"), dtype=np.float32)
                return gray, {
                    "status": "ok",
                    "backend": "pillow",
                    "width_px": int(width),
                    "height_px": int(height),
                }
            except Exception as exc:  # decode error from Pillow
                if backend == "pillow":
                    return None, {
                        "status": "unavailable",
                        "backend": "pillow",
                        "reason": "pillow_decode_failed",
                        "detail": type(exc).__name__,
                    }
                # auto: fall through to stdlib PNG
        elif backend == "pillow":
            return None, {"status": "unavailable", "backend": "pillow", "reason": "pillow_not_installed"}
    if kind == "image/png":
        try:
            width, height, rgb = decode_png_rgb(data)
        except PngDecodeError as exc:
            return None, {
                "status": "unavailable",
                "backend": "stdlib_png",
                "reason": "stdlib_png_decode_failed",
                "detail": str(exc),
            }
        return _rgb_to_luma(rgb), {
            "status": "ok",
            "backend": "stdlib_png",
            "width_px": int(width),
            "height_px": int(height),
        }
    return None, {
        "status": "unavailable",
        "backend": None,
        "reason": "pil_required_for_jpeg_webp_pixel_analysis",
    }


def luma_stats(luma: np.ndarray) -> dict[str, Any]:
    """Basic brightness/contrast/ink statistics on a float32 luma array."""
    total = int(luma.size)
    return {
        "pixels": total,
        "width_px": int(luma.shape[1]),
        "height_px": int(luma.shape[0]),
        "mean_luma": round(float(luma.mean()), 4),
        "std_luma": round(float(luma.std()), 4),
        "min_luma": round(float(luma.min()), 4),
        "max_luma": round(float(luma.max()), 4),
        "ink_ratio": round(float((luma < 128.0).mean()), 6),
        "nonwhite_ratio": round(float((luma < 235.0).mean()), 6),
    }


def laplacian_variance(luma: np.ndarray) -> float:
    """4-neighbour discrete Laplacian variance (heuristic sharpness estimate)."""
    if luma.shape[0] < 3 or luma.shape[1] < 3:
        return 0.0
    center = luma[1:-1, 1:-1]
    lap = (
        4.0 * center
        - luma[:-2, 1:-1]
        - luma[2:, 1:-1]
        - luma[1:-1, :-2]
        - luma[1:-1, 2:]
    )
    return round(float(lap.var()), 6)


__all__ = [
    "JPEG_MAGIC",
    "PNG_MAGIC",
    "PngDecodeError",
    "SUPPORTED_IMAGE_MIME_TYPES",
    "decode_luma",
    "decode_png_rgb",
    "encode_png_rgb",
    "laplacian_variance",
    "luma_stats",
    "parse_image_dimensions",
    "parse_jpeg_dimensions",
    "parse_png_dimensions",
    "parse_webp_dimensions",
    "probe_image_backends",
    "probe_pillow",
    "sniff_image_mime",
]
