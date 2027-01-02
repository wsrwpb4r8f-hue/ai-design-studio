"""C1：多模态输入补齐（PDF 工程图 / 多视图 / 手绘草图 / 语音能力契约）单测。

覆盖：
  * 能力声明：``GET /api/v2/intake/capabilities`` 诚实反映本机真实库探测；
    多视图 ``reconstruction_status="not_executed"`` / ``multi_view_vlm_connected=false``；
    草图不做尺寸识别；语音 ``backend_connected=false`` / ``browser_web_speech_api_eval_only=true``；
  * PDF：正常渲染（PNG 魔数 / 尺寸 / SHA-256 / 确定性 / 可选 base64 / 文本层）、
    坏魔数与非 PDF 伪造 ``%PDF-``、超限（字节 / 页数 / 页面尺寸 / 像素预算 / DPI）、
    活跃内容（JS / URI）与加密拒收、页码选择、无渲染器 / 无任何库时诚实降级；
    pymupdf 与 pypdfium2 两条真实渲染路径（环境具备时）；
  * 多视图：2–6 张、角色校验/默认 unspecified、重复角色、重复内容哈希、
    坏魔数 / MIME 不符、超限、低分辨率与长宽比告警、清晰度（拉普拉斯方差）告警、
    像素后端缺失时诚实 ``sharpness_not_evaluated``；
  * 草图：正常 / 全白 / 过暗 / 低对比 / 低分辨率 / 像素后端不可用降级；
  * 语音：只读契约字段、评估文档存在、未挂载任何 /voice 路由、即使探测到运行时也不改口；
  * API：四个端点 multipart + JSON 两条路径、结构化 4xx、503 降级、零网络 / 零子进程断言；
  * 既有 ``/api/v2/drawing/*`` 端点与契约仍在；受保护文件 0 字节；新文件无本机路径 / 密钥形态。

测试夹具全部用纯 stdlib 现场生成（手写 PDF 结构、zlib PNG 编码、内嵌 JPEG/WebP base64），
不依赖 Pillow / pymupdf / pypdf 是否存在；真实渲染断言在缺少渲染器的环境自动 skip。
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import socket
import struct
import subprocess
import sys
import zlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ais.api_multimodal import JSON_ENCODING, MODULE_NAME, MULTIPART_ENCODING, ROUTER_PREFIX
from ais.config import load_settings
from ais.intake import multimodal as intake_facade
from ais.intake import multiview as mv
from ais.intake import pdf_intake as pdf
from ais.intake import sketch as sk
from ais.intake import voice as voice_mod
from ais.intake.errors import IntakeError
from ais.intake.image_probe import (
    PNG_MAGIC,
    PngDecodeError,
    decode_luma,
    decode_png_rgb,
    encode_png_rgb,
    laplacian_variance,
    luma_stats,
    parse_image_dimensions,
    parse_jpeg_dimensions,
    parse_png_dimensions,
    parse_webp_dimensions,
    probe_pillow,
    sniff_image_mime,
)
from ais.intake.multiview import (
    LOW_RES_VIEW_SIDE_PX,
    MAX_VIEWS,
    MIN_VIEWS,
    MIN_VIEW_SIDE_PX,
    RECONSTRUCTION_NOT_EXECUTED,
    REASON_MULTIVIEW_VLM_NOT_CONNECTED,
    VIEW_ROLES,
    build_multi_view_bundle,
    normalize_view_role,
)
from ais.intake.pdf_intake import (
    DEFAULT_PDF_DPI,
    MAX_PDF_PAGES,
    MAX_RENDER_PIXELS_PER_PAGE,
    MIN_PDF_DPI,
    MAX_PDF_DPI,
    intake_pdf,
    parse_page_selection,
    prescan_pdf_bytes,
    probe_pdf_capabilities,
    scan_pdf_active_content,
    validate_pdf_dpi,
)
from ais.intake.sketch import (
    DIMENSION_RECOGNITION_REASON,
    SKETCH_NOTICE,
    preflight_sketch,
)
from ais.intake.voice import VOICE_EVAL_DOC_REL_PATH, voice_capability_contract
from ais.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]

# 用拼接构造禁用词，避免本测试文件自身包含这些字面量
_FORBIDDEN_PATH_TOKENS = (
    "/work" + "space",
    "." + "scratch",
    "/Us" + "ers/",
    "C" + ":" + chr(92),
    "sk" + "-",
)

def _has_module(name: str) -> bool:
    """True when the module can really be imported in this process (a blocked finder counts as absent)."""
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


_HAS_PYPDFIUM2 = _has_module("pypdfium2")
_HAS_PYPDF = _has_module("pypdf")
_HAS_PYMUPDF = _has_module("pymupdf") or _has_module("fitz")
_HAS_PILLOW = probe_pillow() is not None
_CAPS_AT_IMPORT = probe_pdf_capabilities()
HAS_PDF_RENDERER = bool(_CAPS_AT_IMPORT["can_render_png"])
HAS_PDF_PARSER = bool(_CAPS_AT_IMPORT["can_parse_page_metadata"])
HAS_PDF_TEXT = bool(_CAPS_AT_IMPORT["can_extract_text"])

BASE_COMMIT = "3e542995fe4c3bbb0af4b274077e7e5d2500141c"

# 64x64 真实 JPEG（Pillow 生成，白底黑线框），内嵌避免测试环境必须装 Pillow
JPEG_64_B64 = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAA4KCw0LCQ4NDA0QDw4RFiQXFhQUFiwgIRokNC43NjMuMjI6QVNGOj1OPjIySGJJTlZYXV5dOEVmbW"
    "VabFNbXVn/2wBDAQ8QEBYTFioXFypZOzI7WVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVlZWVn/wAARCABA"
    "AEADASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhBy"
    "JxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKT"
    "lJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAA"
    "AAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRom"
    "JygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExc"
    "bHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwD0aiivH9G0m0srC01bV7P7ZpN3lZJEZw9owcqCQp5U4/ycBgD2"
    "Ciuaj8F+GpYkkisVeNwGVluJCGB6EHd0p3/CD+Hf+gd/5Hk/+KoA6Oiuc/4Qfw7/ANA7/wAjyf8AxVH/AAg/h3/oHf8AkeT/AOKoA6OiuQ1nwd"
    "oNrot/cQ2GyWK3kdG86Q4YKSDy1b3h7/kXNL/69Iv/AEAUAaNc14GjSXwTZRyorxuJVZWGQwMjZBHpXS1zngH/AJE6w/7af+jGoAo/vvBNz/y0"
    "n8OTP7s1ixP5lCf85+910ciSxJJE6vG4DKynIYHoQfSiSNJYnjlRXjcFWVhkMD1BHpXI/vvBNz/y0n8OTP7s1ixP5lCf85+8AdjRTI5EliSSJ1"
    "eNwGVlOQwPQg+lPoAzvEP/ACLmqf8AXpL/AOgGjw9/yLml/wDXpF/6AKPEP/Iuap/16S/+gGjw9/yLml/9ekX/AKAKANGuc8A/8idYf9tP/RjV"
    "0dc54B/5E6w/7af+jGoA6OmSRpLE8cqK8bgqysMhgeoI9KfRQBx377wTc/8ALSfw5M/uzWLE/mUJ/wA5+910ciSxJJE6vG4DKynIYHoQfSiSNJ"
    "YnjlRXjcFWVhkMD1BHpXI/vvBNz/y0n8OTP7s1ixP5lCf85+8AdB4h/wCRc1T/AK9Jf/QDR4e/5FzS/wDr0i/9AFM12RJfDGpSROrxvZysrKch"
    "gUOCD6U/w9/yLml/9ekX/oAoA0a5DwTq+m2vhSxhuNQtIZV8zckkyqw+djyCa6+s7+wdH/6BNh/4DJ/hQAf29o//AEFrD/wJT/Gj+3tH/wCgtY"
    "f+BKf40f2Do/8A0CbD/wABk/wo/sHR/wDoE2H/AIDJ/hQAf29o/wD0FrD/AMCU/wAaZJrWiSxPHLqenPG4KsrToQwPUEZ6U/8AsHR/+gTYf+Ay"
    "f4Uf2Do//QJsP/AZP8KAOF1HULfw7aXtjYX0F/o19FIkUUc6vJaSMp4HOShP5fX73c+Hv+Rc0v8A69Iv/QBR/YOj/wDQJsP/AAGT/CrdnaW9ha"
    "RWtpEsUEQ2oi9B/wDX9+9AH//Z"
)
WEBP_LOSSY_64_B64 = (
    "UklGRsABAABXRUJQVlA4ILQBAADwDACdASpAAEAAPm02l0gkIyIhJggAgA2JaQAW2PwDBzZVRyk6QBxMPw7xbva8/Gf9f/FP4t6TfkL2BP4v/E"
    "PQW6gv9YEf1mCHGba2X6i9UzcrjhXkYI1uhY8gzUU5qOa0+MUk6k3odiVk2UovMGBAAP7/23H///2X9agQ7bmX/elbYbYpBMVP0Nzy/DJW7X7f"
    "T7T/0sPydCOHIkIrGwdzefRujPXh77yX67QbGIr8U/ZRv/xi/vnp6uz1m2H46/+2+n/9Uz8GzGUaAkXIn66QYb/15KLpFqczEGvLVResSZqcqk"
    "Oen1aMIZUtLnE+kSYTCvU1Dau3L59xJk2lN2M3iouE4PQCX67QerAhIJ0y/pukf7vKRdcc/dTT8zZhuEjvvrCVCEwr1NQ2rtsmzisLye0F9MWq"
    "Ltm/vIYyAZirhkiSUDKOycFAq/CRDhfrrwfqjv/xV/9G/r2BACFdPtRvlY//+3v/9Rwr8G237/FcvOM/0maktMK9TU7zHmfV90/qnb9wTINnq7"
    "2++steC2yk3yPD3dH5fqUT4oa1KBI0goPZNsm+A/h+gzF+W18izv3GgAAA"
)
WEBP_LOSSLESS_64_B64 = (
    "UklGRrAAAABXRUJQVlA4TKMAAAAvP8APABcgEEhC2B91ErFgMoT8UbvEgskQ8kftmv/AXwWOattalvW7zA0ikOJF+OVdLA0RvABDatrBxxH9nw"
    "D9gefLo3NJGxTqwdNV6WTakbWhACVOqo7IUIASJ1VHZChAiZOqIzIUoMRJ1REZClDipOqIDAUocVJ1RIYClDipOiJDAUqcVB2RoQAlTqqOyFCA"
    "kiOptkQbFFxdHi2dzDpRR98YAA=="
)


# --------------------------------------------------------------------------- #
# 0) 纯 stdlib 夹具生成器
# --------------------------------------------------------------------------- #
def build_pdf(
    page_sizes: list[tuple[int, int]],
    *,
    text: str = "HELLO C1",
    catalog_extra: bytes = b"",
    page_extra: bytes = b"",
    trailer_extra: bytes = b"",
    long_text_chars: int = 0,
) -> bytes:
    """Build a minimal but structurally valid multi-page PDF (correct xref offsets)."""
    n = len(page_sizes)
    objs: dict[int, bytes] = {}
    page_ids: list[int] = []
    next_id = 3
    extra_text = page_extra.decode("ascii")
    for w, h in page_sizes:
        page_id = next_id
        next_id += 1
        content_id = next_id
        next_id += 1
        if long_text_chars > 0:
            line = ((text + " ") * 10)[:50]
            n_lines = min(85, 1 + long_text_chars // len(line))
            parts = [b"BT /F1 8 Tf 10 820 Td 9 TL\n"]
            for _ in range(n_lines):
                parts.append(f"({line}) Tj T*\n".encode("ascii"))
            parts.append(b"ET\n")
            stream = b"".join(parts)
        else:
            stream = (
                f"BT /F1 12 Tf 20 {h - 30} Td ({text}) Tj ET\n"
                f"0 0 1 RG 2 w 10 10 {w - 20} {h - 20} re S"
            ).encode("ascii")
        objs[content_id] = b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
        page_dict = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w} {h}] {extra_text} "
            f"/Resources << /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >> "
            f"/Contents {content_id} 0 R >>"
        )
        objs[page_id] = page_dict.encode("ascii")
        page_ids.append(page_id)
    objs[1] = b"<< /Type /Catalog /Pages 2 0 R " + catalog_extra + b" >>"
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objs[2] = f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode("ascii")
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: dict[int, int] = {}
    for oid in range(1, next_id):
        offsets[oid] = len(out)
        out += f"{oid} 0 obj\n".encode("ascii") + objs[oid] + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {next_id}\n".encode("ascii")
    out += b"0000000000 65535 f \n"
    for oid in range(1, next_id):
        out += f"{offsets[oid]:010d} 00000 n \n".encode("ascii")
    out += b"trailer\n<< /Size %d /Root 1 0 R " % next_id + trailer_extra + b" >>\n"
    out += f"startxref\n{xref}\n%%EOF\n".encode("ascii")
    return bytes(out)


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def make_png(width: int, height: int, pixel_fn) -> bytes:
    """Encode an 8-bit RGB PNG from ``pixel_fn(x, y) -> (r, g, b)`` using only stdlib."""
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            r, g, b = pixel_fn(x, y)
            raw.extend((r & 0xFF, g & 0xFF, b & 0xFF))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + _png_chunk(b"IEND", b"")
    )


def solid(color: tuple[int, int, int]):
    return lambda x, y: color


def checker(color_a=(0, 0, 0), color_b=(255, 255, 255), block=8):
    return lambda x, y: color_a if ((x // block + y // block) % 2 == 0) else color_b


def sketch_pixels(x: int, y: int) -> tuple[int, int, int]:
    """White paper with dark border + diagonals + a few hatch strokes."""
    if x in (12, 13) or y in (12, 13) or x in (306, 307) or y in (226, 227):
        return (15, 15, 15)
    if abs((x - 12) - (y - 12) * 1.2) < 2.2 and 12 <= x <= 306 and 12 <= y <= 226:
        return (20, 20, 20)
    if abs((x - 307) + (y - 12) * 1.2) < 2.2 and 12 <= x <= 307 and 12 <= y <= 226:
        return (20, 20, 20)
    if 60 <= x <= 240 and 100 <= y <= 102:
        return (10, 10, 10)
    return (248, 248, 248)


def sketch_png(width: int = 320, height: int = 240) -> bytes:
    return make_png(width, height, sketch_pixels)


def detailed_png(width: int = 320, height: int = 280, block: int = 6) -> bytes:
    return make_png(width, height, checker(block=block))


def decode_b64(text: str) -> bytes:
    return base64.b64decode(text)


def _view(filename: str, raw: bytes, content_type: str = "image/png", role=None) -> dict:
    return {"filename": filename, "content_type": content_type, "raw": raw, "role": role}


# --------------------------------------------------------------------------- #
# 1) 能力声明
# --------------------------------------------------------------------------- #
def test_capabilities_facade_contract():
    caps = intake_facade.intake_capabilities()
    assert caps["contract_version"] == "c1-multimodal-intake-v1"
    assert caps["external_calls_made"] is False
    assert caps["secrets_required"] is False
    assert caps["existing_pipeline"]["semantics_changed"] is False
    assert caps["existing_pipeline"]["drawing_extract_endpoint"] == "/api/v2/drawing/extract"
    assert caps["existing_pipeline"]["live_vlm_env_switch"] == "AIS_ENABLE_LIVE_VLM"

    # PDF：字段齐全 + reasons 与 can_render_png 自洽
    pdf_caps = caps["pdf"]
    for key in (
        "available",
        "can_render_png",
        "can_parse_page_metadata",
        "can_extract_text",
        "renderer",
        "renderer_version",
        "page_parser",
        "text_extractor",
        "reasons",
        "limits",
        "security",
    ):
        assert key in pdf_caps, key
    assert pdf_caps["security"]["javascript_executed"] is False
    assert pdf_caps["security"]["external_links_followed"] is False
    assert pdf_caps["security"]["subprocess_spawned"] is False
    assert pdf_caps["external_binaries_used"] is False
    assert ("pdf_renderer_not_installed" in pdf_caps["reasons"]) is (not pdf_caps["can_render_png"])
    assert ("pdf_parser_not_installed" in pdf_caps["reasons"]) is (not pdf_caps["can_parse_page_metadata"])
    assert ("pdf_text_extractor_not_installed" in pdf_caps["reasons"]) is (not pdf_caps["can_extract_text"])
    if pdf_caps["can_render_png"]:
        assert pdf_caps["renderer"] in ("pymupdf", "pypdfium2")
        assert pdf_caps["available"] is True

    # 多视图：明确未接重建
    mv_caps = caps["multiview"]
    assert mv_caps["available"] is True
    assert mv_caps["min_views"] == 2 and mv_caps["max_views"] == 6
    assert mv_caps["roles"] == list(VIEW_ROLES)
    assert mv_caps["reconstruction_status"] == "not_executed"
    assert mv_caps["multi_view_vlm_connected"] is False
    assert mv_caps["geometry_generated"] is False
    assert mv_caps["sharpness_available"] is True
    assert mv_caps["sharpness_backend"] in ("pillow", "stdlib_png")

    # 草图
    sk_caps = caps["sketch"]
    assert sk_caps["available"] is True
    assert sk_caps["dimension_recognition"] is False
    assert sk_caps["dimension_recognition_reason"] == DIMENSION_RECOGNITION_REASON
    assert sk_caps["notice"] == SKETCH_NOTICE

    # 语音：只读评估契约
    v = caps["voice"]
    assert v["backend_connected"] is False
    assert v["browser_web_speech_api_eval_only"] is True
    assert v["cloud_speech_api_called"] is False
    assert v["audio_upload_supported"] is False
    assert v["speech_endpoints_mounted"] is False
    assert v["local_whisper_ready"] is False
    assert v["evaluation_doc"] == "docs/C1_VOICE_INPUT_EVAL.md"
    assert "voice_backend_not_implemented" in v["reasons"]
    json.dumps(caps)  # must be plain JSON-serializable


def test_pdf_probe_matches_real_environment():
    caps = probe_pdf_capabilities()
    if _HAS_PYMUPDF:
        assert caps["renderer"] == "pymupdf"
        assert caps["page_parser"] == "pymupdf"
    elif _HAS_PYPDFIUM2:
        assert caps["renderer"] == "pypdfium2"
    else:
        assert caps["renderer"] is None
        assert "pdf_renderer_not_installed" in caps["reasons"]
    if not _HAS_PYMUPDF and _HAS_PYPDF:
        assert caps["page_parser"] == "pypdf" or _HAS_PYPDFIUM2
    assert caps["detected_backends"]["pymupdf"] is _HAS_PYMUPDF
    assert caps["detected_backends"]["pypdfium2"] is _HAS_PYPDFIUM2
    assert caps["detected_backends"]["pypdf"] is _HAS_PYPDF


def test_pdf_probe_honest_when_no_backend(monkeypatch):
    monkeypatch.setattr(pdf, "_probe_pymupdf", lambda: None)
    monkeypatch.setattr(pdf, "_probe_pypdfium2", lambda: None)
    monkeypatch.setattr(pdf, "_probe_pypdf", lambda: None)
    caps = probe_pdf_capabilities()
    assert caps["available"] is False
    assert caps["can_render_png"] is False
    assert caps["can_parse_page_metadata"] is False
    assert caps["can_extract_text"] is False
    assert caps["renderer"] is None and caps["page_parser"] is None and caps["text_extractor"] is None
    assert caps["reasons"] == [
        "pdf_renderer_not_installed",
        "pdf_parser_not_installed",
        "pdf_text_extractor_not_installed",
    ]


# --------------------------------------------------------------------------- #
# 2) PDF：结构预检 / 上传校验 / 活跃内容 / 加密
# --------------------------------------------------------------------------- #
def test_prescan_accepts_valid_pdf_structure():
    raw = build_pdf([(200, 150), (595, 842)])
    info = prescan_pdf_bytes(raw)
    assert info["header_magic_ok"] is True
    assert info["pdf_version"] == "1.4"
    assert info["eof_marker_ok"] is True
    assert info["xref_kind"] == "table"
    assert info["startxref_offset"] < len(raw)


def test_prescan_rejects_forged_magic_and_broken_structure():
    # 完全不是 PDF
    with pytest.raises(IntakeError) as ei:
        prescan_pdf_bytes(b"GIF89a not a pdf at all")
    assert (ei.value.status_code, ei.value.code) == (415, "PDF_MAGIC_MISMATCH")

    # 伪造 %PDF- 魔数但没有 xref/trailer/EOF
    with pytest.raises(IntakeError) as ei2:
        prescan_pdf_bytes(b"%PDF-1.4\n" + b"forged junk bytes " * 10)
    assert (ei2.value.status_code, ei2.value.code) == (422, "PDF_STRUCTURE_INVALID")

    # 有 header + %%EOF + startxref，但偏移越界
    with pytest.raises(IntakeError) as ei3:
        prescan_pdf_bytes(b"%PDF-1.4\n" + b"x" * 40 + b"\nstartxref\n999999\n%%EOF\n")
    assert (ei3.value.status_code, ei3.value.code) == (422, "PDF_XREF_INVALID")

    # startxref 指向的不是 xref 表/对象
    raw = build_pdf([(200, 150)])
    broken = raw.replace(b"startxref\n", b"startxref\n1\n", 1)
    # 使 startxref 指向对象 1 的中间（不是 xref 关键字也不是 "N M obj"）
    with pytest.raises(IntakeError) as ei4:
        prescan_pdf_bytes(broken[: len(broken) - 10] + b"startxref\n12\n%%EOF\n")
    assert ei4.value.code in ("PDF_XREF_INVALID", "PDF_STRUCTURE_INVALID")

    # 截断
    with pytest.raises(IntakeError) as ei5:
        prescan_pdf_bytes(raw[: len(raw) // 2])
    assert ei5.value.code == "PDF_STRUCTURE_INVALID"

    # 空文件
    with pytest.raises(IntakeError) as ei6:
        prescan_pdf_bytes(b"")
    assert (ei6.value.status_code, ei6.value.code) == (400, "EMPTY_FILE")


def test_validate_pdf_upload_basename_ext_mime_and_size():
    raw = build_pdf([(200, 150)])
    meta = pdf.validate_pdf_upload("../../etc/drawings/Part 01.PDF", "application/pdf; charset=binary", raw)
    assert meta["filename"] == "Part 01.PDF"
    assert meta["extension"] == ".pdf"
    assert meta["content_type"] == "application/pdf"
    assert meta["size_bytes"] == len(raw)
    assert meta["sha256"] == hashlib.sha256(raw).hexdigest()
    assert meta["stored_on_disk"] is False
    assert meta["magic_verified"] is False  # only prescan sets it
    # Windows 风格路径也只留 basename（用拼接构造路径分隔符，避免测试文件自身出现本机路径字面量）
    sep = chr(92)
    win_path = "C" + ":" + sep + "Users" + sep + "x" + sep + "evil.." + sep + "a.pdf"
    meta2 = pdf.validate_pdf_upload(win_path, "application/pdf", raw)
    assert meta2["filename"] == "a.pdf"
    assert ".." not in meta2["filename"] and "/" not in meta2["filename"] and sep not in meta2["filename"]

    with pytest.raises(IntakeError) as e1:
        pdf.validate_pdf_upload("a.png", "image/png", raw)
    assert (e1.value.status_code, e1.value.code) == (415, "UNSUPPORTED_EXTENSION")
    with pytest.raises(IntakeError) as e2:
        pdf.validate_pdf_upload("a.pdf", "text/html", raw)
    assert (e2.value.status_code, e2.value.code) == (415, "UNSUPPORTED_MEDIA_TYPE")
    with pytest.raises(IntakeError) as e3:
        pdf.validate_pdf_upload("a.pdf", "application/pdf", raw, max_upload_bytes=100)
    assert (e3.value.status_code, e3.value.code) == (413, "FILE_TOO_LARGE")
    with pytest.raises(IntakeError) as e4:
        pdf.validate_pdf_upload("a.pdf", "application/pdf", b"")
    assert (e4.value.status_code, e4.value.code) == (400, "EMPTY_FILE")
    with pytest.raises(IntakeError) as e5:
        pdf.validate_pdf_upload("..", "application/pdf", raw)
    assert (e5.value.status_code, e5.value.code) == (400, "INVALID_FILENAME")


def test_active_content_and_encryption_are_rejected_before_parse():
    js_pdf = build_pdf(
        [(200, 150)],
        catalog_extra=b"/OpenAction << /S /JavaScript /JS (app.alert('x')) >>",
    )
    flags = scan_pdf_active_content(js_pdf)
    assert "JavaScript" in flags and "OpenAction" in flags
    with pytest.raises(IntakeError) as ei:
        intake_pdf(js_pdf, filename="js.pdf", content_type="application/pdf")
    assert (ei.value.status_code, ei.value.code) == (422, "PDF_ACTIVE_CONTENT_REJECTED")
    assert "JavaScript" in ei.value.details["flags"]

    uri_pdf = build_pdf(
        [(200, 150)],
        catalog_extra=b"/OpenAction << /S /URI /URI (https://example.invalid/leak) >>",
    )
    with pytest.raises(IntakeError) as ei2:
        intake_pdf(uri_pdf, filename="uri.pdf", content_type="application/pdf")
    assert ei2.value.code == "PDF_ACTIVE_CONTENT_REJECTED"
    assert "URI" in ei2.value.details["flags"]

    embed_pdf = build_pdf([(200, 150)], catalog_extra=b"/Names << /EmbeddedFiles 90 0 R >>")
    with pytest.raises(IntakeError) as ei3:
        intake_pdf(embed_pdf, filename="emb.pdf", content_type="application/pdf")
    assert ei3.value.code == "PDF_ACTIVE_CONTENT_REJECTED"
    assert "EmbeddedFiles" in ei3.value.details["flags"]

    enc_pdf = build_pdf([(200, 150)], trailer_extra=b"/Encrypt 99 0 R ")
    with pytest.raises(IntakeError) as ei4:
        intake_pdf(enc_pdf, filename="enc.pdf", content_type="application/pdf")
    assert (ei4.value.status_code, ei4.value.code) == (422, "PDF_ENCRYPTED")

    # 即使本机完全没有 PDF 库，活跃内容 / 加密也在探测前被拒收（fail-closed）
    plain = build_pdf([(200, 150)])
    assert scan_pdf_active_content(plain) == []


def test_active_content_rejected_even_without_any_pdf_backend(monkeypatch):
    monkeypatch.setattr(pdf, "_probe_pymupdf", lambda: None)
    monkeypatch.setattr(pdf, "_probe_pypdfium2", lambda: None)
    monkeypatch.setattr(pdf, "_probe_pypdf", lambda: None)
    js_pdf = build_pdf([(200, 150)], catalog_extra=b"/OpenAction << /S /JavaScript /JS (1) >>")
    with pytest.raises(IntakeError) as ei:
        intake_pdf(js_pdf, filename="js.pdf", content_type="application/pdf")
    assert ei.value.code == "PDF_ACTIVE_CONTENT_REJECTED"


# --------------------------------------------------------------------------- #
# 3) PDF：页码 / DPI 校验
# --------------------------------------------------------------------------- #
def test_parse_page_selection_variants():
    assert parse_page_selection(None, 3) == [1]
    assert parse_page_selection("", 3) == [1]
    assert parse_page_selection("  ", 3) == [1]
    assert parse_page_selection(2, 3) == [2]
    assert parse_page_selection("all", 3) == [1, 2, 3]
    assert parse_page_selection("3,1-2", 3) == [3, 1, 2]
    assert parse_page_selection("2,2", 3) == [2]
    assert parse_page_selection(" 1 - 3 ", 3) == [1, 2, 3]

    with pytest.raises(IntakeError) as e1:
        parse_page_selection("4", 3)
    assert (e1.value.status_code, e1.value.code) == (422, "PDF_PAGE_OUT_OF_RANGE")
    with pytest.raises(IntakeError) as e2:
        parse_page_selection("0", 3)
    assert e2.value.code == "INVALID_PAGE_SELECTION"
    with pytest.raises(IntakeError) as e3:
        parse_page_selection("3-1", 3)
    assert e3.value.code == "INVALID_PAGE_SELECTION"
    with pytest.raises(IntakeError) as e4:
        parse_page_selection("abc", 3)
    assert e4.value.code == "INVALID_PAGE_SELECTION"
    with pytest.raises(IntakeError) as e5:
        parse_page_selection("1,,2", 3)
    assert e5.value.code == "INVALID_PAGE_SELECTION"
    with pytest.raises(IntakeError) as e6:
        parse_page_selection("1-9", 20)
    assert e6.value.code == "TOO_MANY_PAGES_SELECTED"
    with pytest.raises(IntakeError) as e7:
        parse_page_selection("all", 10)
    assert e7.value.code == "TOO_MANY_PAGES_SELECTED"
    with pytest.raises(IntakeError) as e8:
        parse_page_selection(True, 3)
    assert e8.value.code == "INVALID_PAGE_SELECTION"


def test_validate_pdf_dpi_bounds():
    assert validate_pdf_dpi(MIN_PDF_DPI) == 72
    assert validate_pdf_dpi(MAX_PDF_DPI) == 300
    assert validate_pdf_dpi(150.0) == 150
    for bad in (71, 301, 0, -5, 150.5, True, "150", None):
        with pytest.raises(IntakeError) as ei:
            validate_pdf_dpi(bad)
        assert (ei.value.status_code, ei.value.code) == (422, "INVALID_DPI")
    assert DEFAULT_PDF_DPI == 150


# --------------------------------------------------------------------------- #
# 4) PDF：真实渲染 / 文本 / 不可用降级
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(not HAS_PDF_RENDERER, reason="no local PDF renderer (pymupdf/pypdfium2) in this environment")
def test_intake_pdf_renders_selected_pages_with_real_renderer():
    raw = build_pdf([(200, 150), (595, 842)], text="HELLO C1")
    res = intake_pdf(
        raw,
        filename="../secret/draw.pdf",
        content_type="application/pdf",
        pages="1-2",
        dpi=72,
        include_png=True,
        extract_text=True,
    )
    assert res["status"] == "rendered"
    assert res["renderer"] in ("pymupdf", "pypdfium2")
    assert res["file"]["filename"] == "draw.pdf"
    assert res["file"]["magic_verified"] is True
    assert res["file"]["sha256"] == hashlib.sha256(raw).hexdigest()
    assert res["file"]["stored_on_disk"] is False
    assert res["page_count"] == 2
    assert res["selected_pages"] == [1, 2]
    assert res["dpi"] == 72
    assert res["vlm_connected"] is False and res["geometry_generated"] is False and res["ocr_performed"] is False
    assert res["security"]["javascript_executed"] is False
    assert res["security"]["external_links_followed"] is False
    assert res["security"]["subprocess_spawned"] is False
    assert res["reasons"] == []

    assert [pm["page"] for pm in res["page_metadata"]] == [1, 2]
    assert res["page_metadata"][0]["width_pt"] == 200.0 and res["page_metadata"][0]["height_pt"] == 150.0
    assert res["page_metadata"][1]["width_pt"] == 595.0 and res["page_metadata"][1]["height_pt"] == 842.0

    rendered = res["pages_rendered"]
    assert len(rendered) == 2
    for entry, (exp_w, exp_h) in zip(rendered, [(200, 150), (595, 842)]):
        assert entry["media_type"] == "image/png"
        assert abs(entry["width_px"] - exp_w) <= 1
        assert abs(entry["height_px"] - exp_h) <= 1
        png = base64.b64decode(entry["png_base64"])
        assert png.startswith(PNG_MAGIC)
        assert len(png) == entry["png_bytes"]
        assert hashlib.sha256(png).hexdigest() == entry["sha256"]
        assert parse_png_dimensions(png) == (entry["width_px"], entry["height_px"])

    norm = res["normalized_inputs"]
    assert [n["kind"] for n in norm] == ["pdf_page_raster", "pdf_page_raster"]
    assert norm[0]["page"] == 1 and norm[0]["suggested_role"] == "drawing_page_1"
    assert norm[0]["sha256"] == rendered[0]["sha256"]

    assert res["text"]["status"] == "extracted"
    assert "HELLO C1" in res["text"]["pages"][0]["text"]

    # 确定性：同一输入两次渲染得到同一 SHA-256
    again = intake_pdf(raw, filename="draw.pdf", content_type="application/pdf", pages="1", dpi=72)
    assert again["pages_rendered"][0]["sha256"] == rendered[0]["sha256"]
    # 默认不含 base64
    assert "png_base64" not in again["pages_rendered"][0]


@pytest.mark.skipif(not HAS_PDF_PARSER, reason="no local PDF parser (pymupdf/pypdf/pypdfium2) in this environment")
def test_intake_pdf_defaults_single_page_and_skips_text_when_asked():
    raw = build_pdf([(200, 150), (200, 150), (200, 150)], text="ABC")
    res = intake_pdf(raw, filename="multi.pdf", content_type="application/pdf", extract_text=False)
    assert res["page_count"] == 3
    assert res["selected_pages"] == [1]
    assert res["dpi"] == DEFAULT_PDF_DPI
    assert res["text"]["status"] == "skipped"
    assert res["text"]["pages"] == []
    if HAS_PDF_RENDERER:
        assert res["status"] == "rendered"
        assert len(res["pages_rendered"]) == 1
        assert abs(res["pages_rendered"][0]["width_px"] - 200 * DEFAULT_PDF_DPI / 72) <= 2
        assert "png_base64" not in res["pages_rendered"][0]
    else:
        assert res["status"] == "unavailable"
        assert res["pages_rendered"] == []
        assert "pdf_renderer_not_installed" in res["reasons"]


@pytest.mark.skipif(not HAS_PDF_PARSER, reason="no local PDF parser in this environment")
def test_intake_pdf_rotation_reports_display_geometry():
    raw = build_pdf([(200, 150)], page_extra=b"/Rotate 90")
    res = intake_pdf(raw, filename="rot.pdf", content_type="application/pdf", pages="1", extract_text=False)
    pm = res["page_metadata"][0]
    assert pm["rotation"] == 90
    assert (pm["width_pt"], pm["height_pt"]) == (150.0, 200.0)


@pytest.mark.skipif(not (HAS_PDF_PARSER and _HAS_PYPDFIUM2), reason="pypdfium2 not installed")
def test_intake_pdf_pypdfium2_renderer_path(monkeypatch):
    monkeypatch.setattr(pdf, "_probe_pymupdf", lambda: None)
    caps = probe_pdf_capabilities()
    assert caps["renderer"] == "pypdfium2"
    raw = build_pdf([(200, 150)], text="HELLO C1")
    res = intake_pdf(
        raw,
        filename="d.pdf",
        content_type="application/pdf",
        pages="1",
        dpi=72,
        include_png=True,
        extract_text=True,
    )
    assert res["status"] == "rendered"
    assert res["renderer"] == "pypdfium2"
    entry = res["pages_rendered"][0]
    assert (entry["width_px"], entry["height_px"]) == (200, 150)
    png = base64.b64decode(entry["png_base64"])
    assert png.startswith(PNG_MAGIC)
    assert parse_png_dimensions(png) == (200, 150)
    assert hashlib.sha256(png).hexdigest() == entry["sha256"]
    # 文本优先用 pypdf（若在）或 pypdfium2 文本层
    assert res["text"]["status"] == "extracted"
    assert "HELLO C1" in res["text"]["pages"][0]["text"]


def test_intake_pdf_unavailable_without_renderer_returns_honest_metadata(monkeypatch):
    """No renderer: status=unavailable + reasons, never a fabricated image (parser may still give metadata)."""
    monkeypatch.setattr(pdf, "_probe_pymupdf", lambda: None)
    monkeypatch.setattr(pdf, "_probe_pypdfium2", lambda: None)
    raw = build_pdf([(200, 150), (595, 842)], text="HELLO C1")
    res = intake_pdf(raw, filename="draw.pdf", content_type="application/pdf", pages="1-2")
    assert res["status"] == "unavailable"
    assert "pdf_renderer_not_installed" in res["reasons"]
    assert res["pages_rendered"] == []
    assert res["normalized_inputs"] == []
    assert res["renderer"] is None
    assert res["geometry_generated"] is False and res["vlm_connected"] is False
    if HAS_PDF_PARSER:  # pypdf still present in this environment -> honest metadata is returned
        assert res["page_count"] == 2
        assert len(res["page_metadata"]) == 2
        assert res["selected_pages"] == [1, 2]
    else:
        assert res["page_count"] is None and res["page_metadata"] == []


def test_intake_pdf_unavailable_when_nothing_installed(monkeypatch):
    monkeypatch.setattr(pdf, "_probe_pymupdf", lambda: None)
    monkeypatch.setattr(pdf, "_probe_pypdfium2", lambda: None)
    monkeypatch.setattr(pdf, "_probe_pypdf", lambda: None)
    raw = build_pdf([(200, 150)], text="HELLO C1")
    res = intake_pdf(raw, filename="draw.pdf", content_type="application/pdf")
    assert res["status"] == "unavailable"
    assert "pdf_renderer_not_installed" in res["reasons"]
    assert "pdf_parser_not_installed" in res["reasons"]
    assert res["page_count"] is None
    assert res["page_metadata"] == []
    assert res["pages_rendered"] == []
    assert res["structure_prescan"]["header_magic_ok"] is True
    assert res["file"]["magic_verified"] is True


@pytest.mark.skipif(not HAS_PDF_PARSER, reason="no local PDF parser in this environment")
def test_intake_pdf_limits_page_bomb_size_and_pixel_budget(monkeypatch):
    # 页数超限（把上限临时降为 2）
    monkeypatch.setattr(pdf, "MAX_PDF_PAGES", 2)
    three = build_pdf([(200, 150)] * 3)
    with pytest.raises(IntakeError) as e1:
        intake_pdf(three, filename="a.pdf", content_type="application/pdf")
    assert (e1.value.status_code, e1.value.code) == (422, "PDF_PAGE_COUNT_EXCEEDED")
    monkeypatch.undo()

    # 单页超尺寸（8000 x 600 pt 超过 7200pt 边长上限）
    huge_side = build_pdf([(8000, 600)])
    with pytest.raises(IntakeError) as e2:
        intake_pdf(huge_side, filename="a.pdf", content_type="application/pdf")
    assert (e2.value.status_code, e2.value.code) == (422, "PDF_PAGE_TOO_LARGE")
    assert e2.value.details["page"] == 1

    # 面积上限（6000 x 5000 pt = 30M pt2 > 25M）
    huge_area = build_pdf([(6000, 5000)])
    with pytest.raises(IntakeError) as e3:
        intake_pdf(huge_area, filename="a.pdf", content_type="application/pdf")
    assert e3.value.code == "PDF_PAGE_TOO_LARGE"

    # 像素预算：3000x2000 pt @300dpi ~ 104 MPix > 40 MPix
    big = build_pdf([(3000, 2000)])
    with pytest.raises(IntakeError) as e4:
        intake_pdf(big, filename="a.pdf", content_type="application/pdf", dpi=300)
    assert (e4.value.status_code, e4.value.code) == (422, "PDF_RENDER_PIXEL_BUDGET_EXCEEDED")
    assert e4.value.details["page"] == 1
    assert e4.value.details["max_render_pixels_per_page"] == MAX_RENDER_PIXELS_PER_PAGE

    # 同一份大图在 72 dpi 下预算够用
    ok = intake_pdf(big, filename="a.pdf", content_type="application/pdf", dpi=72, extract_text=False)
    assert ok["status"] in ("rendered", "unavailable")
    assert ok["page_count"] == 1

    # 页码越界
    normal = build_pdf([(200, 150)])
    with pytest.raises(IntakeError) as e5:
        intake_pdf(normal, filename="a.pdf", content_type="application/pdf", pages="2")
    assert e5.value.code == "PDF_PAGE_OUT_OF_RANGE"

    # DPI 非法
    with pytest.raises(IntakeError) as e6:
        intake_pdf(normal, filename="a.pdf", content_type="application/pdf", dpi=600)
    assert e6.value.code == "INVALID_DPI"


@pytest.mark.skipif(not (HAS_PDF_PARSER and HAS_PDF_TEXT), reason="no local PDF text extractor in this environment")
def test_intake_pdf_text_is_truncated_per_page():
    raw = build_pdf([(595, 842)], long_text_chars=6000)
    res = intake_pdf(raw, filename="long.pdf", content_type="application/pdf", extract_text=True, pages="1")
    text = res["text"]
    assert text["status"] == "extracted"
    entry = text["pages"][0]
    assert entry["truncated"] is True
    assert entry["chars"] == pdf.MAX_TEXT_CHARS_PER_PAGE == 2000
    assert len(entry["text"]) <= pdf.MAX_TEXT_CHARS_PER_PAGE
    assert text["total_chars"] <= pdf.MAX_TEXT_CHARS_TOTAL


def test_pdf_intake_never_touches_sockets_or_subprocesses(monkeypatch):
    _install_no_network_guard(monkeypatch)
    raw = build_pdf([(200, 150)], text="HELLO C1")
    caps = probe_pdf_capabilities()  # must not need network
    assert "reasons" in caps
    res = intake_pdf(raw, filename="a.pdf", content_type="application/pdf", pages="1", dpi=72)
    assert res["status"] in ("rendered", "unavailable")


# --------------------------------------------------------------------------- #
# 5) 图像头探测 + 纯 stdlib PNG 解码
# --------------------------------------------------------------------------- #
def test_image_header_parsers_cover_png_jpeg_webp():
    png = make_png(37, 19, solid((10, 20, 30)))
    assert sniff_image_mime(png) == "image/png"
    assert parse_image_dimensions(png) == (37, 19)

    jpeg = decode_b64(JPEG_64_B64)
    assert sniff_image_mime(jpeg) == "image/jpeg"
    assert parse_jpeg_dimensions(jpeg) == (64, 64)
    assert parse_image_dimensions(jpeg) == (64, 64)

    webp_lossy = decode_b64(WEBP_LOSSY_64_B64)
    assert sniff_image_mime(webp_lossy) == "image/webp"
    assert parse_webp_dimensions(webp_lossy) == (64, 64)
    assert parse_image_dimensions(webp_lossy) == (64, 64)

    webp_ll = decode_b64(WEBP_LOSSLESS_64_B64)
    assert sniff_image_mime(webp_ll) == "image/webp"
    assert parse_webp_dimensions(webp_ll) == (64, 64)

    # 不可识别 / 截断：诚实返回 None，不猜
    assert sniff_image_mime(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>") is None
    assert parse_image_dimensions(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8) is None
    assert parse_jpeg_dimensions(jpeg[:20]) is None
    assert parse_webp_dimensions(webp_lossy[:25]) is None


def test_stdlib_png_decoder_and_encoder_roundtrip():
    png = sketch_png(96, 72)
    w, h, rgb = decode_png_rgb(png)
    assert (w, h) == (96, 72)
    assert rgb.shape == (72, 96, 3) and rgb.dtype.name == "uint8"

    # 用纯 stdlib 编码器写回，再解码应与原始像素完全一致
    enc = encode_png_rgb(w, h, rgb)
    assert enc.startswith(PNG_MAGIC)
    w2, h2, rgb2 = decode_png_rgb(enc)
    assert (w2, h2) == (w, h)
    assert (rgb2 == rgb).all()

    # 截断/坏 zlib 数据：抛 PngDecodeError，而不是返回假图
    with pytest.raises(PngDecodeError):
        decode_png_rgb(png[:40])
    broken = png[:33] + bytes([png[33] ^ 0xFF]) + png[34:]
    with pytest.raises(PngDecodeError):
        decode_png_rgb(broken)


def test_decode_luma_stdlib_and_pillow_agree_when_both_exist():
    png = sketch_png(64, 48)
    luma_std, info_std = decode_luma(png, "image/png", backend="stdlib_png")
    assert luma_std is not None and info_std["backend"] == "stdlib_png"
    stats_std = luma_stats(luma_std)
    assert stats_std["mean_luma"] > 150
    if _HAS_PILLOW:
        luma_pil, info_pil = decode_luma(png, "image/png", backend="pillow")
        assert luma_pil is not None and info_pil["backend"] == "pillow"
        stats_pil = luma_stats(luma_pil)
        assert abs(stats_std["mean_luma"] - stats_pil["mean_luma"]) <= 1.0
        assert abs(stats_std["std_luma"] - stats_pil["std_luma"]) <= 1.5
        assert abs(laplacian_variance(luma_std) - laplacian_variance(luma_pil)) <= max(
            1.0, laplacian_variance(luma_pil) * 0.05
        )


def test_decode_luma_honest_failures(monkeypatch):
    luma, info = decode_luma(b"not an image", None)
    assert luma is None and info["reason"] == "unsupported_image_format"
    # 显式要求 Pillow，但把 Pillow 探测屏蔽 -> 诚实不可用
    monkeypatch.setattr("ais.intake.image_probe._import_pillow", lambda: None)
    luma2, info2 = decode_luma(make_png(8, 8, solid((1, 2, 3))), "image/png", backend="pillow")
    assert luma2 is None and info2["reason"] == "pillow_not_installed"
    # auto 模式下退回纯 stdlib PNG 解码器
    luma3, info3 = decode_luma(make_png(8, 8, solid((1, 2, 3))), "image/png")
    assert luma3 is not None and info3["backend"] == "stdlib_png"
    # JPEG 在无 Pillow 时不可解码，诚实返回 None + reason
    luma4, info4 = decode_luma(decode_b64(JPEG_64_B64), "image/jpeg")
    assert luma4 is None and info4["reason"] == "pil_required_for_jpeg_webp_pixel_analysis"


# --------------------------------------------------------------------------- #
# 6) 多视图
# --------------------------------------------------------------------------- #
def test_multiview_accepts_2_to_6_views_and_builds_structured_bundle():
    raw_views = [detailed_png(320, 280, block=5), detailed_png(320, 280, block=6), detailed_png(300, 300, block=7)]
    views = [
        _view("front.png", raw_views[0], role="front"),
        _view("top.png", raw_views[1], role="top"),
        _view("iso.png", raw_views[2], role="iso"),
    ]
    bundle = build_multi_view_bundle(views)
    d = bundle.to_dict()
    assert d["bundle_version"] == "multiview-intake-v1"
    assert d["view_count"] == 3
    assert d["roles_present"] == ["front", "top", "iso"]
    assert d["missing_common_roles"] == ["right"]
    assert d["warnings"] == [], d["warnings"]
    assert d["all_checks_passed"] is True
    assert d["hard_checks_passed"] is True
    assert d["has_warnings"] is False
    # 绝不编造重建结果
    assert d["reconstruction_status"] == RECONSTRUCTION_NOT_EXECUTED == "not_executed"
    assert d["multi_view_vlm_connected"] is False
    assert d["geometry_generated"] is False
    assert d["reconstruction_reasons"] == [REASON_MULTIVIEW_VLM_NOT_CONNECTED]

    for i, v in enumerate(d["views"]):
        assert v["view_id"] == f"view_{i + 1}"
        assert v["index"] == i + 1
        assert v["sha256"] == hashlib.sha256(raw_views[i]).hexdigest()
        assert v["magic_verified"] is True and v["magic_signature"] == "image/png"
        assert v["stored_on_disk"] is False and v["raw_bytes_retained"] is False
        assert v["width_px"] >= 280 and v["height_px"] >= 280
        assert v["aspect_ratio"] == round(v["width_px"] / v["height_px"], 4)
        assert v["sharpness"]["status"] == "estimated"
        assert v["sharpness"]["level"] == "ok"
        assert v["sharpness"]["method"] == "laplacian_variance"
        assert v["sharpness"]["laplacian_variance"] >= v["sharpness"]["threshold_blurry"]
    assert d["views"][0]["role"] == "front" and d["views"][2]["role"] == "iso"

    # bundle_id 由内容+角色确定性派生
    again = build_multi_view_bundle(views).to_dict()
    assert again["bundle_id"] == d["bundle_id"]
    assert len(d["bundle_id"]) == 64

    # 2 张也可以；6 张也可以
    two = build_multi_view_bundle(views[:2])
    assert two.view_count == 2
    six_raw = [detailed_png(300, 280, block=3 + i) for i in range(6)]
    six_roles = ["front", "top", "right", "left", "back", "iso"]
    six = build_multi_view_bundle([_view(f"{r}.png", six_raw[i], role=r) for i, r in enumerate(six_roles)])
    assert six.view_count == 6 and six.roles_present == six_roles
    assert six.missing_common_roles == []


def test_normalize_view_role_rules():
    assert normalize_view_role(None) == "unspecified"
    assert normalize_view_role("") == "unspecified"
    assert normalize_view_role("   ") == "unspecified"
    assert normalize_view_role(" FRONT ") == "front"
    assert normalize_view_role("Iso") == "iso"
    assert normalize_view_role("unspecified") == "unspecified"
    with pytest.raises(IntakeError) as ei:
        normalize_view_role("bottom")
    assert (ei.value.status_code, ei.value.code) == (422, "INVALID_VIEW_ROLE")
    assert ei.value.details["allowed_roles"] == list(VIEW_ROLES)
    with pytest.raises(IntakeError) as ei2:
        normalize_view_role(3)
    assert ei2.value.code == "INVALID_VIEW_ROLE"


def test_multiview_defaults_to_unspecified_and_allows_multiple():
    views = [_view("a.png", detailed_png(300, 300, 5)), _view("b.png", detailed_png(300, 300, 6))]
    bundle = build_multi_view_bundle(views).to_dict()
    assert [v["role"] for v in bundle["views"]] == ["unspecified", "unspecified"]
    assert bundle["roles_present"] == ["unspecified"]
    assert bundle["missing_common_roles"] == ["front", "top", "right"]


def test_multiview_rejects_count_out_of_range():
    one = [_view("a.png", detailed_png(300, 300, 5))]
    with pytest.raises(IntakeError) as e1:
        build_multi_view_bundle(one)
    assert (e1.value.status_code, e1.value.code) == (422, "TOO_FEW_VIEWS")
    assert e1.value.details["min_views"] == MIN_VIEWS and e1.value.details["max_views"] == MAX_VIEWS

    seven = [_view(f"v{i}.png", detailed_png(300, 300, 4 + i)) for i in range(7)]
    with pytest.raises(IntakeError) as e2:
        build_multi_view_bundle(seven)
    assert (e2.value.status_code, e2.value.code) == (422, "TOO_MANY_VIEWS")
    assert e2.value.details["view_count"] == 7


def test_multiview_rejects_duplicate_content_and_duplicate_role():
    img = detailed_png(300, 300, 5)
    dup_content = [_view("front.png", img, role="front"), _view("top.png", img, role="top")]
    with pytest.raises(IntakeError) as e1:
        build_multi_view_bundle(dup_content)
    assert (e1.value.status_code, e1.value.code) == (422, "DUPLICATE_IMAGE_CONTENT")
    assert e1.value.details["duplicates"][0]["view_indices"] == [1, 2]
    assert e1.value.details["duplicates"][0]["roles"] == ["front", "top"]

    dup_role = [
        _view("a.png", detailed_png(300, 300, 5), role="front"),
        _view("b.png", detailed_png(300, 300, 6), role="front"),
    ]
    with pytest.raises(IntakeError) as e2:
        build_multi_view_bundle(dup_role)
    assert (e2.value.status_code, e2.value.code) == (422, "DUPLICATE_VIEW_ROLE")
    assert e2.value.details["role"] == "front"
    assert e2.value.details["view_indices"] == [1, 2]


def test_multiview_rejects_bad_magic_mime_and_extension():
    good = detailed_png(300, 300, 5)
    other = detailed_png(300, 300, 6)

    # SVG 伪装成 png -> 415（XSS 内容拒收 / 魔数不符）
    svg = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
    with pytest.raises(IntakeError) as e1:
        build_multi_view_bundle([_view("a.png", svg, role="front"), _view("b.png", other, role="top")])
    assert e1.value.status_code == 415
    assert e1.value.code in ("XSS_CONTENT_REJECTED", "MAGIC_MISMATCH")
    assert e1.value.details["view_index"] == 1

    # 扩展名与声明 MIME 一致（.jpg + image/jpeg）但真实魔数是 PNG
    with pytest.raises(IntakeError) as e2:
        build_multi_view_bundle(
            [_view("a.jpg", good, content_type="image/jpeg", role="front"), _view("b.png", other, role="top")]
        )
    assert (e2.value.status_code, e2.value.code) == (415, "MAGIC_MISMATCH")

    # 扩展名与声明 MIME 不一致
    with pytest.raises(IntakeError) as e2b:
        build_multi_view_bundle(
            [_view("a.png", good, content_type="image/jpeg", role="front"), _view("b.png", other, role="top")]
        )
    assert (e2b.value.status_code, e2b.value.code) == (415, "MIME_EXTENSION_MISMATCH")

    # 不支持的扩展名
    with pytest.raises(IntakeError) as e3:
        build_multi_view_bundle([_view("a.gif", good, content_type="image/png", role="front"), _view("b.png", other, role="top")])
    assert (e3.value.status_code, e3.value.code) == (415, "UNSUPPORTED_EXTENSION")

    # 空文件
    with pytest.raises(IntakeError) as e4:
        build_multi_view_bundle([_view("a.png", b"", role="front"), _view("b.png", other, role="top")])
    assert (e4.value.status_code, e4.value.code) == (400, "EMPTY_FILE")


def test_multiview_rejects_size_resolution_and_pixel_budget():
    a = detailed_png(300, 300, 5)
    b = detailed_png(300, 300, 6)

    with pytest.raises(IntakeError) as e1:
        build_multi_view_bundle([_view("a.png", a), _view("b.png", b)], max_view_bytes=200)
    assert (e1.value.status_code, e1.value.code) == (413, "FILE_TOO_LARGE")
    assert e1.value.details["view_index"] == 1

    with pytest.raises(IntakeError) as e2:
        build_multi_view_bundle([_view("a.png", a), _view("b.png", b)], max_total_bytes=len(a) * 2 - 10)
    assert (e2.value.status_code, e2.value.code) == (413, "BUNDLE_TOO_LARGE")

    tiny1, tiny2 = make_png(32, 32, checker(block=4)), make_png(48, 48, checker(block=4))
    with pytest.raises(IntakeError) as e3:
        build_multi_view_bundle([_view("a.png", tiny1), _view("b.png", tiny2)])
    assert (e3.value.status_code, e3.value.code) == (422, "IMAGE_RESOLUTION_TOO_LOW")
    assert e3.value.details["min_side_px"] == MIN_VIEW_SIDE_PX

    # 长宽比异常 -> 仅告警，不拒绝
    wide1 = make_png(1000, 100, checker(block=5))
    wide2 = detailed_png(300, 300, 6)
    bundle = build_multi_view_bundle(
        [_view("a.png", wide1, role="front"), _view("b.png", wide2, role="top")]
    ).to_dict()
    codes = {(w["code"], w["view_index"]) for w in bundle["warnings"]}
    assert ("unusual_aspect_ratio", 1) in codes
    assert ("low_resolution", 1) in codes  # short side 100 < 256
    assert bundle["views"][0]["aspect_ratio"] == 10.0
    assert bundle["checks"]["no_warnings"] is False
    assert bundle["all_checks_passed"] is False
    assert bundle["hard_checks_passed"] is True

    # 像素预算守卫（把上限调小触发）
    orig = mv.MAX_VIEW_PIXELS
    mv.MAX_VIEW_PIXELS = 1000
    try:
        with pytest.raises(IntakeError) as e4:
            build_multi_view_bundle([_view("a.png", a), _view("b.png", b)])
        assert (e4.value.status_code, e4.value.code) == (422, "IMAGE_PIXEL_BUDGET_EXCEEDED")
    finally:
        mv.MAX_VIEW_PIXELS = orig


def test_multiview_sharpness_warnings_for_blurry_or_low_detail_view():
    white = make_png(300, 300, solid((255, 255, 255)))
    detailed = detailed_png(300, 300, 6)
    bundle = build_multi_view_bundle(
        [_view("front.png", white, role="front"), _view("top.png", detailed, role="top")]
    ).to_dict()
    assert bundle["views"][0]["sharpness"]["status"] == "estimated"
    assert bundle["views"][0]["sharpness"]["level"] == "possibly_blurry"
    assert bundle["views"][0]["sharpness"]["laplacian_variance"] < bundle["views"][0]["sharpness"]["threshold_blurry"]
    assert bundle["views"][1]["sharpness"]["level"] == "ok"
    assert [w["code"] for w in bundle["warnings"]].count("possibly_blurry") == 1
    assert bundle["warnings"][0]["role"] == "front" and bundle["warnings"][0]["view_index"] == 1
    assert bundle["checks"]["sharpness_ok_for_all_evaluated"] is False
    assert bundle["checks"]["sharpness_evaluated_for_all_views"] is True
    # 仍是成功的输入包（清晰度只是告警）
    assert bundle["view_count"] == 2 and bundle["reconstruction_status"] == "not_executed"


def test_multiview_jpeg_and_webp_views_use_header_dimensions():
    jpeg = decode_b64(JPEG_64_B64)
    webp_ls = decode_b64(WEBP_LOSSY_64_B64)
    webp_ll = decode_b64(WEBP_LOSSLESS_64_B64)
    views = [
        _view("front.jpg", jpeg, content_type="image/jpeg", role="front"),
        _view("top.webp", webp_ls, content_type="image/webp", role="top"),
        _view("iso.webp", webp_ll, content_type="image/webp", role="iso"),
    ]
    bundle = build_multi_view_bundle(views).to_dict()
    assert bundle["view_count"] == 3
    assert [v["magic_signature"] for v in bundle["views"]] == ["image/jpeg", "image/webp", "image/webp"]
    assert all((v["width_px"], v["height_px"]) == (64, 64) for v in bundle["views"])
    assert bundle["reconstruction_status"] == "not_executed"
    # 64 px 短边 -> 低分辨率告警
    codes = {w["code"] for w in bundle["warnings"]}
    assert "low_resolution" in codes
    for v in bundle["views"]:
        if _HAS_PILLOW:
            assert v["sharpness"]["status"] == "estimated" and v["sharpness"]["backend"] == "pillow"
        else:
            assert v["sharpness"]["status"] == "not_evaluated"
            assert v["sharpness"]["reason"] == "pil_required_for_jpeg_webp_pixel_analysis"
    if not _HAS_PILLOW:
        assert "sharpness_not_evaluated" in codes


def test_multiview_sharpness_not_evaluated_when_pixel_backend_missing(monkeypatch):
    monkeypatch.setattr(
        mv,
        "decode_luma",
        lambda raw, mime=None: (None, {"status": "unavailable", "backend": None, "reason": "pil_required_for_jpeg_webp_pixel_analysis"}),
    )
    a, b = detailed_png(300, 300, 5), detailed_png(300, 300, 6)
    bundle = build_multi_view_bundle([_view("a.png", a), _view("b.png", b)]).to_dict()
    assert all(v["sharpness"]["status"] == "not_evaluated" for v in bundle["views"])
    assert all(v["sharpness"]["reason"] == "pil_required_for_jpeg_webp_pixel_analysis" for v in bundle["views"])
    assert [w["code"] for w in bundle["warnings"]].count("sharpness_not_evaluated") == 2
    assert bundle["checks"]["sharpness_evaluated_for_all_views"] is False
    # 告警而已：包仍然成功返回
    assert bundle["hard_checks_passed"] is True
    assert bundle["view_count"] == 2


# --------------------------------------------------------------------------- #
# 7) 草图预检
# --------------------------------------------------------------------------- #
def test_sketch_normal_hand_drawn_image_is_ok():
    res = preflight_sketch(sketch_png(320, 240), filename="hand sketch.png", content_type="image/png")
    assert res["status"] == "checked"
    q = res["quality"]
    assert q["status"] == "analyzed"
    assert q["verdict"] == "ok"
    assert q["issues"] == []
    assert q["checks"] == {"not_blank": True, "not_too_dark": True, "has_contrast": True}
    assert q["backend"] in ("pillow", "stdlib_png")
    assert 100 < q["mean_luma"] < 250
    assert q["std_luma"] > 20
    assert q["ink_ratio"] > 0.005
    assert res["warnings"] == [] and res["has_warnings"] is False
    assert res["resolution"] == {
        "width_px": 320,
        "height_px": 240,
        "min_side_px": 240,
        "max_side_px": 320,
        "megapixels": 0.0768,
        "aspect_ratio": round(320 / 240, 4),
    }

    # 诚实标注：不含精确尺寸、不做尺寸识别
    assert res["clarification"]["notice"] == SKETCH_NOTICE == "手绘草图含非精确尺寸，建议补充关键尺寸或互动澄清"
    assert len(res["clarification"]["questions"]) >= 3
    assert res["clarification"]["is_exact_dimension_source"] is False
    assert res["dimension_recognition"]["executed"] is False
    assert res["dimension_recognition"]["backend_connected"] is False
    assert res["dimension_recognition"]["reason"] == DIMENSION_RECOGNITION_REASON
    assert res["vlm_connected"] is False and res["geometry_generated"] is False


def test_sketch_blank_white_is_detected():
    res = preflight_sketch(make_png(320, 240, solid((255, 255, 255))), filename="blank.png", content_type="image/png")
    q = res["quality"]
    assert q["verdict"] == "poor"
    assert q["issues"] == ["blank_or_near_white"]
    assert q["checks"]["not_blank"] is False
    assert q["mean_luma"] >= 254.9 and q["ink_ratio"] == 0.0
    assert "blank_or_near_white" in [w["code"] for w in res["warnings"]]
    assert res["clarification"]["notice"] == SKETCH_NOTICE


def test_sketch_too_dark_is_detected():
    res = preflight_sketch(make_png(320, 240, solid((15, 15, 15))), filename="dark.png", content_type="image/png")
    q = res["quality"]
    assert q["verdict"] == "poor"
    assert q["issues"] == ["too_dark"]
    assert q["checks"]["not_too_dark"] is False
    assert q["mean_luma"] < sk.DARK_MEAN_MAX
    assert q["ink_ratio"] == 1.0
    assert "too_dark" in [w["code"] for w in res["warnings"]]


def test_sketch_low_contrast_and_low_resolution_warnings():
    faint = make_png(320, 240, lambda x, y: (120, 120, 120) if (x % 2 == 0) else (134, 134, 134))
    res = preflight_sketch(faint, filename="faint.png", content_type="image/png")
    q = res["quality"]
    assert q["verdict"] == "poor"
    assert q["issues"] == ["low_contrast"]
    assert q["checks"]["has_contrast"] is False
    assert "low_contrast" in [w["code"] for w in res["warnings"]]

    small = sketch_png(120, 120)
    res2 = preflight_sketch(small, filename="small.png", content_type="image/png")
    assert res2["quality"]["issues"] == []
    assert res2["quality"]["verdict"] == "warning"
    assert "low_resolution" in [w["code"] for w in res2["warnings"]]
    assert res2["resolution"]["min_side_px"] == 120 < sk.LOW_RES_SKETCH_SIDE_PX

    # 极端长宽比也告警（不拒绝）
    strip = make_png(960, 120, sketch_pixels)
    res3 = preflight_sketch(strip, filename="strip.png", content_type="image/png")
    assert "extreme_aspect_ratio" in [w["code"] for w in res3["warnings"]]


def test_sketch_rejects_too_small_bad_format_and_oversize():
    with pytest.raises(IntakeError) as e1:
        preflight_sketch(make_png(32, 32, solid((0, 0, 0))), filename="tiny.png", content_type="image/png")
    assert (e1.value.status_code, e1.value.code) == (422, "IMAGE_RESOLUTION_TOO_LOW")

    svg = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"
    with pytest.raises(IntakeError) as e2:
        preflight_sketch(svg, filename="x.png", content_type="image/png")
    assert e2.value.status_code == 415

    with pytest.raises(IntakeError) as e3:
        preflight_sketch(sketch_png(320, 240), filename="big.png", content_type="image/png", max_upload_bytes=100)
    assert (e3.value.status_code, e3.value.code) == (413, "FILE_TOO_LARGE")

    with pytest.raises(IntakeError) as e4:
        preflight_sketch(sketch_png(320, 240), filename="x.txt", content_type="text/plain")
    assert (e4.value.status_code, e4.value.code) == (415, "UNSUPPORTED_EXTENSION")

    with pytest.raises(IntakeError) as e5:
        preflight_sketch(sketch_png(320, 240), filename="x.png", content_type="image/jpeg")
    assert (e5.value.status_code, e5.value.code) == (415, "MIME_EXTENSION_MISMATCH")


def test_sketch_pixel_backend_unavailable_degrades_honestly(monkeypatch):
    monkeypatch.setattr(
        sk,
        "decode_luma",
        lambda raw, mime=None: (None, {"status": "unavailable", "backend": None, "reason": "pil_required_for_jpeg_webp_pixel_analysis"}),
    )
    res = preflight_sketch(decode_b64(JPEG_64_B64), filename="sk.jpg", content_type="image/jpeg")
    assert res["status"] == "partially_checked"
    q = res["quality"]
    assert q["status"] == "unavailable"
    assert q["verdict"] == "unchecked"
    assert q["reason"] == "pil_required_for_jpeg_webp_pixel_analysis"
    assert q["checks"] == {"not_blank": None, "not_too_dark": None, "has_contrast": None}
    assert "pixel_analysis_unavailable" in [w["code"] for w in res["warnings"]]
    assert res["resolution"]["width_px"] == 64
    # 仍然如实给出澄清建议 + 未做尺寸识别
    assert res["clarification"]["notice"] == SKETCH_NOTICE
    assert res["dimension_recognition"]["executed"] is False


# --------------------------------------------------------------------------- #
# 8) 语音：只读契约 + 文档
# --------------------------------------------------------------------------- #
def test_voice_contract_is_read_only_and_doc_exists():
    contract = voice_capability_contract()
    assert contract["backend_connected"] is False
    assert contract["browser_web_speech_api_eval_only"] is True
    assert contract["cloud_speech_api_called"] is False
    assert contract["audio_upload_supported"] is False
    assert contract["speech_endpoints_mounted"] is False
    assert contract["local_whisper_ready"] is False
    assert contract["supported_now"] == []
    assert "audio_upload_and_transcription" in contract["not_supported"]
    assert contract["web_speech_api"]["network_free"] is False
    assert contract["web_speech_api"]["implemented"] is False
    assert contract["evaluation_doc"] == VOICE_EVAL_DOC_REL_PATH
    assert "voice_backend_not_implemented" in contract["reasons"]
    assert "voice_eval_document_only" in contract["reasons"]

    doc = REPO_ROOT / VOICE_EVAL_DOC_REL_PATH
    assert doc.is_file()
    text = doc.read_text(encoding="utf-8")
    for token in (
        "Web Speech API",
        "backend_connected=false",
        "browser_web_speech_api_eval_only=true",
        "Whisper",
        "不调用任何云端语音 API",
    ):
        assert token in text, token


def test_voice_contract_stays_unconnected_even_if_runtime_detected(monkeypatch):
    monkeypatch.setattr(
        voice_mod,
        "probe_voice_runtimes",
        lambda: {"whisper_module": True, "faster_whisper_module": True, "whisper_cpp_cli": True},
    )
    contract = voice_capability_contract()
    assert contract["local_whisper_installed"] is True
    # 探测到运行时也不改口：未接线 -> backend_connected 恒 False、ready 恒 False
    assert contract["backend_connected"] is False
    assert contract["local_whisper_ready"] is False
    assert "local_whisper_not_installed" not in contract["reasons"]


# --------------------------------------------------------------------------- #
# 9) HTTP API
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def api_app(tmp_path_factory):
    root = tmp_path_factory.mktemp("ais-c1-intake-api")
    settings = load_settings(root=root, env={})
    settings.data_dir = root / "data"
    app = create_app(settings=settings, enable_live_vlm=False)
    return app


@pytest.fixture(scope="module")
def api_client(api_app):
    return TestClient(api_app)


def test_api_capabilities_endpoint(api_client):
    r = api_client.get(f"{ROUTER_PREFIX}/capabilities")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["module"] == MODULE_NAME
    assert body["contract_version"] == "c1-multimodal-intake-v1"
    assert body["voice"]["backend_connected"] is False
    assert body["voice"]["browser_web_speech_api_eval_only"] is True
    assert body["multiview"]["multi_view_vlm_connected"] is False
    assert body["server_limits"]["hard_max_upload_bytes"] == 10 * 1024 * 1024
    assert body["server_limits"]["max_upload_bytes"] == 10 * 1024 * 1024
    # 不含本机路径
    blob = json.dumps(body, ensure_ascii=False)
    for token in _FORBIDDEN_PATH_TOKENS:
        assert token not in blob


def test_api_openapi_lists_new_routes_and_no_voice_route(api_client):
    paths = api_client.get("/api/openapi.json").json()["paths"]
    assert f"{ROUTER_PREFIX}/capabilities" in paths and "get" in paths[f"{ROUTER_PREFIX}/capabilities"]
    for route in ("pdf", "multiview", "sketch"):
        assert f"{ROUTER_PREFIX}/{route}" in paths, route
        assert "post" in paths[f"{ROUTER_PREFIX}/{route}"]
    # 既有 drawing 端点仍在（语义未改）
    assert "/api/v2/drawing/extract" in paths
    assert "/api/v2/drawing/contract" in paths
    # 语音：绝不挂载任何路由
    voice_paths = [p for p in paths if p.startswith(f"{ROUTER_PREFIX}/voice")]
    assert voice_paths == []
    assert all("voice" not in p.lower() for p in paths)


def test_api_drawing_contract_unchanged_with_live_vlm_disabled(api_client):
    r = api_client.get("/api/v2/drawing/contract")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["default_mode"] == "replay"
    assert body["live_vlm_enabled"] is False
    assert body["zero_external_calls_by_default"] is True


def test_api_pdf_multipart_and_json(api_client):
    pdf_bytes = build_pdf([(200, 150)], text="HELLO C1")
    caps = api_client.get(f"{ROUTER_PREFIX}/capabilities").json()["pdf"]
    r = api_client.post(
        f"{ROUTER_PREFIX}/pdf",
        files={"file": ("draw.pdf", pdf_bytes, "application/pdf")},
        data={"pages": "1", "dpi": "72", "include_png": "true"},
    )
    if caps["can_render_png"]:
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True and body["module"] == MODULE_NAME
        assert body["status"] == "rendered"
        assert body["file"]["filename"] == "draw.pdf" and body["file"]["magic_verified"] is True
        assert len(body["pages_rendered"]) == 1
        entry = body["pages_rendered"][0]
        assert base64.b64decode(entry["png_base64"]).startswith(PNG_MAGIC)
        assert body["vlm_connected"] is False and body["geometry_generated"] is False
        assert body["text"]["status"] in ("extracted", "partial", "unavailable")
    else:
        assert r.status_code == 503, r.text
        body = r.json()
        assert body["ok"] is False and body["status"] == "unavailable"
        assert body["error"]["code"] == "PDF_RENDERER_UNAVAILABLE"
        assert "pdf_renderer_not_installed" in body["error"]["reasons"]
        assert body["pages_rendered"] == []
    blob = json.dumps(body, ensure_ascii=False)
    for token in _FORBIDDEN_PATH_TOKENS:
        assert token not in blob

    # JSON + base64 路径
    r2 = api_client.post(
        f"{ROUTER_PREFIX}/pdf",
        json={
            "filename": "draw.pdf",
            "content_type": "application/pdf",
            "pdf_base64": base64.b64encode(pdf_bytes).decode("ascii"),
            "pages": "1",
            "dpi": 72,
            "include_png": False,
            "extract_text": False,
        },
    )
    assert r2.status_code == r.status_code
    body2 = r2.json()
    if caps["can_render_png"]:
        assert "png_base64" not in body2["pages_rendered"][0]
        assert body2["text"]["status"] == "skipped"
        assert body2["pages_rendered"][0]["sha256"] == body["pages_rendered"][0]["sha256"]


def test_api_pdf_unavailable_returns_503_with_reasons(api_client, monkeypatch):
    monkeypatch.setattr(pdf, "_probe_pymupdf", lambda: None)
    monkeypatch.setattr(pdf, "_probe_pypdfium2", lambda: None)
    monkeypatch.setattr(pdf, "_probe_pypdf", lambda: None)
    pdf_bytes = build_pdf([(200, 150)], text="HELLO C1")
    r = api_client.post(
        f"{ROUTER_PREFIX}/pdf",
        files={"file": ("draw.pdf", pdf_bytes, "application/pdf")},
        data={"pages": "1"},
    )
    assert r.status_code == 503, r.text
    body = r.json()
    assert body["ok"] is False and body["module"] == MODULE_NAME
    assert body["status"] == "unavailable"
    assert body["error"]["code"] == "PDF_RENDERER_UNAVAILABLE"
    assert "pdf_renderer_not_installed" in body["error"]["reasons"]
    assert body["pages_rendered"] == []
    assert body["normalized_inputs"] == []
    assert body["geometry_generated"] is False
    assert "png_base64" not in r.text


def test_api_pdf_validation_errors(api_client, api_app, monkeypatch):
    good = build_pdf([(200, 150)])
    # 非法 DPI（在任何渲染前就拒绝）
    r = api_client.post(
        f"{ROUTER_PREFIX}/pdf",
        files={"file": ("a.pdf", good, "application/pdf")},
        data={"dpi": "999"},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_DPI"
    r = api_client.post(
        f"{ROUTER_PREFIX}/pdf",
        files={"file": ("a.pdf", good, "application/pdf")},
        data={"dpi": "abc"},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_DPI"

    # 缺 file 字段 / 文件字段名不对 / 多文件
    r = api_client.post(f"{ROUTER_PREFIX}/pdf", files={"upload": ("a.pdf", good, "application/pdf")})
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNKNOWN_FILE_FIELD"
    r = api_client.post(f"{ROUTER_PREFIX}/pdf", files={"pages": (None, "1")})
    assert r.status_code == 422 and r.json()["error"]["code"] == "MISSING_FILE_FIELD"
    r = api_client.post(
        f"{ROUTER_PREFIX}/pdf",
        files=[("file", ("a.pdf", good, "application/pdf")), ("file", ("b.pdf", good, "application/pdf"))],
    )
    assert r.status_code == 422

    # 请求 Content-Type 不支持
    r = api_client.post(f"{ROUTER_PREFIX}/pdf", content=b"%PDF-1.4", headers={"content-type": "text/plain"})
    assert r.status_code == 415 and r.json()["error"]["code"] == "UNSUPPORTED_REQUEST_CONTENT_TYPE"

    # JSON base64 错误
    r = api_client.post(f"{ROUTER_PREFIX}/pdf", json={"filename": "a.pdf", "content_type": "application/pdf"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_BASE64"
    r = api_client.post(
        f"{ROUTER_PREFIX}/pdf",
        json={"filename": "a.pdf", "content_type": "application/pdf", "pdf_base64": "data:application/pdf;base64,AAAA"},
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_BASE64"
    r = api_client.post(
        f"{ROUTER_PREFIX}/pdf",
        json={"filename": "a.pdf", "content_type": "application/pdf", "pdf_base64": "!!!not-base64!!!"},
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_BASE64"
    r = api_client.post(f"{ROUTER_PREFIX}/pdf", content=b"{not json", headers={"content-type": JSON_ENCODING})
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_JSON"

    # 上传层错误：错误扩展名 / 伪造魔数 / 活跃内容 / 加密
    r = api_client.post(f"{ROUTER_PREFIX}/pdf", files={"file": ("a.txt", good, "application/pdf")})
    assert r.status_code == 415 and r.json()["error"]["code"] == "UNSUPPORTED_EXTENSION"
    r = api_client.post(f"{ROUTER_PREFIX}/pdf", files={"file": ("a.pdf", b"<html>not pdf</html>", "application/pdf")})
    assert r.status_code == 415 and r.json()["error"]["code"] == "PDF_MAGIC_MISMATCH"
    forged = b"%PDF-1.4\n" + b"not actually a pdf" * 5 + b"\n%%EOF\n"
    r = api_client.post(f"{ROUTER_PREFIX}/pdf", files={"file": ("a.pdf", forged, "application/pdf")})
    assert r.status_code == 422 and r.json()["error"]["code"] == "PDF_STRUCTURE_INVALID"
    js_pdf = build_pdf([(200, 150)], catalog_extra=b"/OpenAction << /S /JavaScript /JS (1) >>")
    r = api_client.post(f"{ROUTER_PREFIX}/pdf", files={"file": ("a.pdf", js_pdf, "application/pdf")})
    assert r.status_code == 422 and r.json()["error"]["code"] == "PDF_ACTIVE_CONTENT_REJECTED"
    assert r.json()["error"]["flags"]

    # 通过 app.state 调低上传上限：413
    monkeypatch.setattr(api_app.state, "intake_max_upload_bytes", 512, raising=False)
    big = build_pdf([(600, 800)] * 3)
    assert len(big) > 512
    r = api_client.post(f"{ROUTER_PREFIX}/pdf", files={"file": ("a.pdf", big, "application/pdf")})
    assert r.status_code == 413 and r.json()["error"]["code"] == "FILE_TOO_LARGE"


def test_api_multiview_multipart_and_json(api_client):
    a, b, c = detailed_png(320, 280, 5), detailed_png(320, 280, 6), detailed_png(300, 300, 7)
    files = [
        ("files", ("front.png", a, "image/png")),
        ("files", ("top.png", b, "image/png")),
        ("files", ("iso.png", c, "image/png")),
    ]
    r = api_client.post(f"{ROUTER_PREFIX}/multiview", files=files, data={"roles": "front,top,iso"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["module"] == MODULE_NAME
    assert body["view_count"] == 3
    assert body["roles_present"] == ["front", "top", "iso"]
    assert body["reconstruction_status"] == "not_executed"
    assert body["multi_view_vlm_connected"] is False
    assert body["geometry_generated"] is False
    assert body["all_checks_passed"] is True
    assert [v["sha256"] for v in body["views"]] == [
        hashlib.sha256(a).hexdigest(),
        hashlib.sha256(b).hexdigest(),
        hashlib.sha256(c).hexdigest(),
    ]
    blob = json.dumps(body, ensure_ascii=False)
    for token in _FORBIDDEN_PATH_TOKENS:
        assert token not in blob

    # JSON + roles JSON 数组；字段名用 "file" 也接受
    r2 = api_client.post(
        f"{ROUTER_PREFIX}/multiview",
        json={
            "views": [
                {"filename": "f.png", "content_type": "image/png", "image_base64": base64.b64encode(a).decode(), "role": "front"},
                {"filename": "t.png", "content_type": "image/png", "image_base64": base64.b64encode(b).decode(), "role": "top"},
                {"filename": "s.png", "content_type": "image/png", "image_base64": base64.b64encode(c).decode(), "role": None},
            ]
        },
    )
    assert r2.status_code == 200, r2.text
    body2 = r2.json()
    assert [v["role"] for v in body2["views"]] == ["front", "top", "unspecified"]

    files3 = [("file", ("f.png", a, "image/png")), ("file", ("t.png", b, "image/png"))]
    r3 = api_client.post(f"{ROUTER_PREFIX}/multiview", files=files3, data={"roles": '["front", "top"]'})
    assert r3.status_code == 200, r3.text
    assert r3.json()["roles_present"] == ["front", "top"]


def test_api_multiview_validation_errors(api_client, api_app, monkeypatch):
    a, b = detailed_png(320, 280, 5), detailed_png(320, 280, 6)
    r = api_client.post(f"{ROUTER_PREFIX}/multiview", files=[("files", ("a.png", a, "image/png"))])
    assert r.status_code == 422 and r.json()["error"]["code"] == "TOO_FEW_VIEWS"

    seven = [("files", (f"v{i}.png", detailed_png(300, 300, 3 + i), "image/png")) for i in range(7)]
    r = api_client.post(f"{ROUTER_PREFIX}/multiview", files=seven)
    assert r.status_code == 422 and r.json()["error"]["code"] == "TOO_MANY_VIEWS"

    files = [("files", ("a.png", a, "image/png")), ("files", ("b.png", b, "image/png"))]
    r = api_client.post(f"{ROUTER_PREFIX}/multiview", files=files, data={"roles": "front,top,iso"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "ROLE_COUNT_MISMATCH"

    r = api_client.post(f"{ROUTER_PREFIX}/multiview", files=files, data={"roles": "front,bottom"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_VIEW_ROLE"
    assert "unspecified" in r.json()["error"]["allowed_roles"]

    dup = [("files", ("a.png", a, "image/png")), ("files", ("b.png", a, "image/png"))]
    r = api_client.post(f"{ROUTER_PREFIX}/multiview", files=dup, data={"roles": "front,top"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "DUPLICATE_IMAGE_CONTENT"

    r = api_client.post(
        f"{ROUTER_PREFIX}/multiview",
        files=[("pics", ("a.png", a, "image/png")), ("pics", ("b.png", b, "image/png"))],
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNKNOWN_FILE_FIELD"

    r = api_client.post(f"{ROUTER_PREFIX}/multiview", json={"views": "nope"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_REQUEST"
    r = api_client.post(f"{ROUTER_PREFIX}/multiview", json={"views": [1, 2]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_REQUEST"

    r = api_client.post(f"{ROUTER_PREFIX}/multiview", content=b"x", headers={"content-type": "text/plain"})
    assert r.status_code == 415 and r.json()["error"]["code"] == "UNSUPPORTED_REQUEST_CONTENT_TYPE"

    # 总大小通过 app.state 调低 -> 413
    monkeypatch.setattr(api_app.state, "intake_max_bundle_bytes", len(a) + 10, raising=False)
    r = api_client.post(f"{ROUTER_PREFIX}/multiview", files=files)
    assert r.status_code == 413 and r.json()["error"]["code"] == "BUNDLE_TOO_LARGE"


def test_api_sketch_multipart_json_and_errors(api_client, api_app, monkeypatch):
    normal = sketch_png(320, 240)
    r = api_client.post(f"{ROUTER_PREFIX}/sketch", files={"file": ("hand.png", normal, "image/png")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["module"] == MODULE_NAME
    assert body["status"] == "checked"
    assert body["quality"]["verdict"] == "ok"
    assert body["clarification"]["notice"] == SKETCH_NOTICE
    assert body["dimension_recognition"]["executed"] is False

    blank = make_png(300, 220, solid((255, 255, 255)))
    r2 = api_client.post(
        f"{ROUTER_PREFIX}/sketch",
        json={"filename": "blank.png", "content_type": "image/png", "image_base64": base64.b64encode(blank).decode()},
    )
    assert r2.status_code == 200, r2.text
    body2 = r2.json()
    assert body2["quality"]["verdict"] == "poor"
    assert "blank_or_near_white" in [w["code"] for w in body2["warnings"]]

    tiny = make_png(32, 32, solid((0, 0, 0)))
    r3 = api_client.post(f"{ROUTER_PREFIX}/sketch", files={"file": ("tiny.png", tiny, "image/png")})
    assert r3.status_code == 422 and r3.json()["error"]["code"] == "IMAGE_RESOLUTION_TOO_LOW"

    r4 = api_client.post(f"{ROUTER_PREFIX}/sketch", files={"file": ("x.png", normal, "image/jpeg")})
    assert r4.status_code == 415 and r4.json()["error"]["code"] == "MIME_EXTENSION_MISMATCH"

    r5 = api_client.post(f"{ROUTER_PREFIX}/sketch", files={"x": (None, "1")})
    assert r5.status_code == 422 and r5.json()["error"]["code"] == "MISSING_FILE_FIELD"

    r6 = api_client.post(f"{ROUTER_PREFIX}/sketch", content=b"x", headers={"content-type": "text/plain"})
    assert r6.status_code == 415 and r6.json()["error"]["code"] == "UNSUPPORTED_REQUEST_CONTENT_TYPE"

    r7 = api_client.post(
        f"{ROUTER_PREFIX}/sketch",
        json={"filename": "x.png", "content_type": "image/png", "image_base64": "not base64 !!"},
    )
    assert r7.status_code == 400 and r7.json()["error"]["code"] == "INVALID_BASE64"

    monkeypatch.setattr(api_app.state, "intake_max_upload_bytes", 64, raising=False)
    r8 = api_client.post(f"{ROUTER_PREFIX}/sketch", files={"file": ("hand.png", normal, "image/png")})
    assert r8.status_code == 413 and r8.json()["error"]["code"] == "FILE_TOO_LARGE"


def _install_no_network_guard(monkeypatch):
    """Block INET/INET6 sockets and subprocess spawning (AF_UNIX self-pipes stay allowed for asyncio)."""
    real_socket = socket.socket
    inet_families = {socket.AF_INET, socket.AF_INET6}

    def _guarded_socket(family=socket.AF_INET, *args, **kwargs):
        if family in inet_families:
            raise AssertionError("outbound network access is forbidden for C1 intake")
        return real_socket(family, *args, **kwargs)

    def _boom(*args, **kwargs):
        raise AssertionError("subprocess spawning is forbidden for C1 intake")

    monkeypatch.setattr(socket, "socket", _guarded_socket)
    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(subprocess, "run", _boom)


def test_api_endpoints_never_touch_network_or_subprocess(api_client, monkeypatch):
    _install_no_network_guard(monkeypatch)

    assert api_client.get(f"{ROUTER_PREFIX}/capabilities").status_code == 200

    pdf_bytes = build_pdf([(200, 150)], text="HELLO C1")
    r_pdf = api_client.post(
        f"{ROUTER_PREFIX}/pdf",
        files={"file": ("a.pdf", pdf_bytes, "application/pdf")},
        data={"pages": "1", "dpi": "72", "extract_text": "false"},
    )
    assert r_pdf.status_code in (200, 503)

    a, b = detailed_png(320, 280, 5), detailed_png(320, 280, 6)
    r_mv = api_client.post(
        f"{ROUTER_PREFIX}/multiview",
        files=[("files", ("a.png", a, "image/png")), ("files", ("b.png", b, "image/png"))],
        data={"roles": "front,top"},
    )
    assert r_mv.status_code == 200

    r_sk = api_client.post(
        f"{ROUTER_PREFIX}/sketch", files={"file": ("s.png", sketch_png(320, 240), "image/png")}
    )
    assert r_sk.status_code == 200


# --------------------------------------------------------------------------- #
# 10) 卫生：受保护文件 0 字节 / 新文件无本机路径与密钥形态
# --------------------------------------------------------------------------- #
PROTECTED_11 = [
    "ais/llm/prompts.py",
    "ais/checks/assertions.py",
    "docs/schema/prompt_lock.m3_v2.json",
    "docs/schema/prompt_lock.m3_v3.json",
    "docs/schema/prompt_lock.m3_v4.json",
    ".github/workflows/ci.yml",
    "docs/schema/cloud_contract.v1.schema.json",
    "docs/schema/cloud_contract.v1_1.schema.json",
    "docs/schema/cloud_contract.v1_2.schema.json",
    "pyproject.toml",
    "ais/assembly/drawing_svg.py",
]

NEW_FILES = [
    "ais/intake/__init__.py",
    "ais/intake/errors.py",
    "ais/intake/common.py",
    "ais/intake/image_probe.py",
    "ais/intake/pdf_intake.py",
    "ais/intake/multiview.py",
    "ais/intake/sketch.py",
    "ais/intake/voice.py",
    "ais/intake/multimodal.py",
    "ais/api_multimodal.py",
    "docs/C1_VOICE_INPUT_EVAL.md",
]


def test_protected_11_files_have_zero_byte_diff_vs_base():
    try:
        which = subprocess.run(["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20)
    except Exception:  # pragma: no cover - 无 git 环境
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")
    diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", *PROTECTED_11],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"protected files changed: {diff.stdout}"


def test_server_mounts_multimodal_router_with_three_lines():
    src = (REPO_ROOT / "ais" / "server.py").read_text(encoding="utf-8")
    assert "from ais.api_multimodal import build_multimodal_router" in src
    assert src.count("app.include_router(build_multimodal_router())") == 1
    assert src.count("build_multimodal_router") == 2  # import + include_router, nothing else


def test_new_files_have_no_local_paths_or_secrets():
    for rel in NEW_FILES:
        p = REPO_ROOT / rel
        assert p.is_file(), rel
        text = p.read_text(encoding="utf-8")
        for token in _FORBIDDEN_PATH_TOKENS:
            assert token not in text, f"{rel} contains forbidden token {token!r}"


def test_new_files_do_not_import_vlm_or_network_clients():
    for rel in [f for f in NEW_FILES if f.startswith("ais/")]:
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for bad in ("requests", "httpx", "urllib.request", "vlm_client", "GEMINI_API_KEY", "openai"):
            assert bad not in src, f"{rel} references forbidden external client token {bad!r}"
