"""C1 multimodal input intake facade: PDF drawings, multi-view images, sketches, voice contract.

This module is the single entry point that aggregates the honest capability
probe for every C1 input channel.  It performs no network calls, reads no
secrets, installs nothing, and never modifies the existing drawing pipeline
(``AIS_ENABLE_LIVE_VLM`` / ``POST /api/v2/drawing/extract`` semantics untouched).
"""

from __future__ import annotations

from typing import Any

from ais.intake import multiview as _multiview
from ais.intake import pdf_intake as _pdf
from ais.intake import sketch as _sketch
from ais.intake import voice as _voice
from ais.intake.errors import IntakeError
from ais.intake.image_probe import (
    JPEG_MAGIC,
    PNG_MAGIC,
    decode_png_rgb,
    encode_png_rgb,
    parse_image_dimensions,
    probe_image_backends,
    sniff_image_mime,
)
from ais.intake.multiview import MultiViewBundle, build_multi_view_bundle, normalize_view_role
from ais.intake.pdf_intake import intake_pdf, parse_page_selection, probe_pdf_capabilities
from ais.intake.sketch import preflight_sketch
from ais.intake.voice import voice_capability_contract

CONTRACT_VERSION = "c1-multimodal-intake-v1"


def intake_capabilities() -> dict[str, Any]:
    """Honest, read-only capability document for every C1 intake channel."""
    pdf = probe_pdf_capabilities()
    image_backends = probe_image_backends()
    voice = voice_capability_contract()
    pixel_ok = bool(image_backends["pixel_analysis_available"])

    multiview = {
        "available": True,
        "min_views": _multiview.MIN_VIEWS,
        "max_views": _multiview.MAX_VIEWS,
        "roles": list(_multiview.VIEW_ROLES),
        "named_roles": list(_multiview.NAMED_VIEW_ROLES),
        "default_role": _multiview.DEFAULT_VIEW_ROLE,
        "max_view_bytes": _multiview.DEFAULT_MAX_VIEW_BYTES,
        "max_total_bytes": _multiview.DEFAULT_MAX_TOTAL_BYTES,
        "min_side_px": _multiview.MIN_VIEW_SIDE_PX,
        "recommended_min_side_px": _multiview.LOW_RES_VIEW_SIDE_PX,
        "max_side_px": _multiview.MAX_VIEW_SIDE_PX,
        "max_pixels_per_view": _multiview.MAX_VIEW_PIXELS,
        "sharpness_backend": image_backends["pixel_analysis_backend"],
        "sharpness_available": pixel_ok,
        "decodable_mime_types": list(image_backends["decodable_mime_types"]),
        "reconstruction_status": _multiview.RECONSTRUCTION_NOT_EXECUTED,
        "multi_view_vlm_connected": False,
        "geometry_generated": False,
        "reasons": [] if pixel_ok else ["pixel_analysis_unavailable"],
        "notes": [
            "多视图入口仅做格式/尺寸/去重/清晰度校验并输出结构化 MultiViewBundle；未接入多视图 VLM 重建，不生成 3D 几何。",
        ],
    }

    sketch = {
        "available": True,
        "pixel_analysis_available": pixel_ok,
        "pixel_analysis_backend": image_backends["pixel_analysis_backend"],
        "decodable_mime_types": list(image_backends["decodable_mime_types"]),
        "dimension_recognition": False,
        "dimension_recognition_reason": _sketch.DIMENSION_RECOGNITION_REASON,
        "min_side_px": _sketch.MIN_SKETCH_SIDE_PX,
        "low_resolution_side_px": _sketch.LOW_RES_SKETCH_SIDE_PX,
        "notice": _sketch.SKETCH_NOTICE,
        "reasons": ([] if pixel_ok else ["pixel_analysis_unavailable"])
        + list(image_backends["reasons"]),
        "notes": [
            "草图入口只做轻量质量预检（空白/过暗/低对比/低分辨率）并给出澄清建议；不识别尺寸，不生成几何。",
        ],
    }

    return {
        "contract_version": CONTRACT_VERSION,
        "pdf": pdf,
        "multiview": multiview,
        "sketch": sketch,
        "voice": voice,
        "image_backends": image_backends,
        "existing_pipeline": {
            "drawing_extract_endpoint": "/api/v2/drawing/extract",
            "live_vlm_env_switch": "AIS_ENABLE_LIVE_VLM",
            "semantics_changed": False,
            "note": "C1 未改动既有 drawing / VLM 端点与 AIS_ENABLE_LIVE_VLM 语义。",
        },
        "external_calls_made": False,
        "secrets_required": False,
        "notes": [
            "所有 C1 能力均为零真实 Key、零外部网络调用：PDF/多视图/草图在内存中校验，语音仅为只读评估契约。",
            "能力探测结果来自当前进程真实可导入的本地库与文件头解析，未安装的组件如实写入 reasons[]。",
        ],
    }


__all__ = [
    "CONTRACT_VERSION",
    "IntakeError",
    "JPEG_MAGIC",
    "MultiViewBundle",
    "PNG_MAGIC",
    "build_multi_view_bundle",
    "decode_png_rgb",
    "encode_png_rgb",
    "intake_capabilities",
    "intake_pdf",
    "normalize_view_role",
    "parse_image_dimensions",
    "parse_page_selection",
    "preflight_sketch",
    "probe_image_backends",
    "probe_pdf_capabilities",
    "sniff_image_mime",
    "voice_capability_contract",
]
