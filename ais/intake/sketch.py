"""Hand-drawn sketch pre-flight (C1): lightweight real image quality checks + clarification advice.

This is **not** a dimension recogniser: no OCR, no VLM, no line/arrow parsing.
It only decodes the image to a luma array and reports honest, threshold-based
quality observations (blank / near-white, too dark, low contrast, low resolution)
plus the clarification advice for hand-drawn sketches.
"""

from __future__ import annotations

from typing import Any

from ais.api_v2_contract import UploadValidationError, validate_image_upload_bytes
from ais.intake.common import from_upload_validation_error
from ais.intake.errors import IntakeError
from ais.intake.image_probe import (
    decode_luma,
    laplacian_variance,
    luma_stats,
    parse_image_dimensions,
)

SKETCH_NOTICE = "手绘草图含非精确尺寸，建议补充关键尺寸或互动澄清"
DIMENSION_RECOGNITION_REASON = "hand_drawn_dimension_recognition_not_implemented"

MIN_SKETCH_SIDE_PX = 64
LOW_RES_SKETCH_SIDE_PX = 192
MAX_SKETCH_SIDE_PX = 16384
MAX_SKETCH_PIXELS = 40_000_000
DEFAULT_MAX_SKETCH_BYTES = 10 * 1024 * 1024

# Thresholds on a 0..255 luma scale (documented in the response so callers can see the rules).
BLANK_STD_MAX = 2.5
BLANK_INK_RATIO_MAX = 0.0015
DARK_MEAN_MAX = 60.0
DARK_INK_RATIO_MIN = 0.80
LOW_CONTRAST_STD_MIN = 10.0
EXTREME_ASPECT_RATIO = 5.0

CLARIFICATION_QUESTIONS: tuple[str, ...] = (
    "请确认草图所示零件的整体外形尺寸（长 × 宽 × 高，单位 mm，或直接给出你能量到的主要尺寸）。",
    "请补充关键孔 / 槽特征：孔径、数量、孔距 / 中心距与相对基准边的位置。",
    "请说明草图未标注的壁厚、台阶高度、倒角 / 圆角等细节，以及哪些尺寸是精确值、哪些只是示意。",
    "如有已知视图比例、单位（mm / inch）或参考实物尺寸，请一并注明。",
)


def _thresholds() -> dict[str, Any]:
    return {
        "min_side_px": MIN_SKETCH_SIDE_PX,
        "low_resolution_side_px": LOW_RES_SKETCH_SIDE_PX,
        "blank_std_max": BLANK_STD_MAX,
        "blank_ink_ratio_max": BLANK_INK_RATIO_MAX,
        "dark_mean_max": DARK_MEAN_MAX,
        "dark_ink_ratio_min": DARK_INK_RATIO_MIN,
        "low_contrast_std_min": LOW_CONTRAST_STD_MIN,
        "extreme_aspect_ratio": EXTREME_ASPECT_RATIO,
    }


def preflight_sketch(
    raw: bytes,
    *,
    filename: Any,
    content_type: Any,
    max_upload_bytes: int = DEFAULT_MAX_SKETCH_BYTES,
) -> dict[str, Any]:
    """Validate one sketch image and run lightweight quality checks (no dimension recognition)."""
    data = bytes(raw)
    try:
        meta = validate_image_upload_bytes(filename, content_type, data, max_upload_bytes=max_upload_bytes)
    except UploadValidationError as exc:
        raise from_upload_validation_error(exc) from None

    mime = meta["magic_signature"]
    dims = parse_image_dimensions(data, mime)
    if dims is None:
        raise IntakeError(
            422,
            "IMAGE_HEADER_UNREADABLE",
            f"cannot read {mime} pixel dimensions from the sketch image",
            detected_content_type=mime,
        )
    width_px, height_px = dims
    min_side = min(width_px, height_px)
    max_side = max(width_px, height_px)
    if min_side < MIN_SKETCH_SIDE_PX:
        raise IntakeError(
            422,
            "IMAGE_RESOLUTION_TOO_LOW",
            f"sketch image is {width_px}x{height_px} px; the short side must be >= {MIN_SKETCH_SIDE_PX} px",
            width_px=width_px,
            height_px=height_px,
            min_side_px=MIN_SKETCH_SIDE_PX,
        )
    if max_side > MAX_SKETCH_SIDE_PX:
        raise IntakeError(
            422,
            "IMAGE_RESOLUTION_TOO_LARGE",
            f"sketch image is {width_px}x{height_px} px; the long side must be <= {MAX_SKETCH_SIDE_PX} px",
            width_px=width_px,
            height_px=height_px,
            max_side_px=MAX_SKETCH_SIDE_PX,
        )
    if width_px * height_px > MAX_SKETCH_PIXELS:
        raise IntakeError(
            422,
            "IMAGE_PIXEL_BUDGET_EXCEEDED",
            f"sketch image has {width_px * height_px} pixels (max {MAX_SKETCH_PIXELS})",
            width_px=width_px,
            height_px=height_px,
            max_pixels=MAX_SKETCH_PIXELS,
        )

    aspect = round(width_px / height_px, 4)
    warnings: list[dict[str, Any]] = []
    issues: list[str] = []

    def _warn(code: str, message: str) -> None:
        warnings.append({"code": code, "message": message})

    if min_side < LOW_RES_SKETCH_SIDE_PX:
        _warn(
            "low_resolution",
            f"short side is {min_side} px (< {LOW_RES_SKETCH_SIDE_PX} px); small dimensions may be unreadable",
        )
    if aspect > EXTREME_ASPECT_RATIO or aspect < 1.0 / EXTREME_ASPECT_RATIO:
        _warn(
            "extreme_aspect_ratio",
            f"aspect ratio {aspect} is outside {1.0 / EXTREME_ASPECT_RATIO:.2f}..{EXTREME_ASPECT_RATIO:.2f}",
        )

    luma, info = decode_luma(data, mime)
    if luma is None:
        quality: dict[str, Any] = {
            "status": "unavailable",
            "backend": info.get("backend"),
            "reason": info.get("reason"),
            "detail": info.get("detail"),
            "verdict": "unchecked",
            "issues": [],
            "checks": {
                "not_blank": None,
                "not_too_dark": None,
                "has_contrast": None,
            },
            "thresholds": _thresholds(),
            "note": "像素分析后端不可用（JPEG/WebP 需要 Pillow）；仅完成文件头尺寸/格式/大小校验，未做亮度/对比度判断。",
        }
        _warn("pixel_analysis_unavailable", f"pixel analysis backend unavailable ({info.get('reason')})")
        status = "partially_checked"
    else:
        stats = luma_stats(luma)
        lap_var = laplacian_variance(luma)
        is_blank = stats["ink_ratio"] <= BLANK_INK_RATIO_MAX or (
            stats["std_luma"] <= BLANK_STD_MAX and stats["mean_luma"] >= 200.0
        )
        is_dark = stats["mean_luma"] < DARK_MEAN_MAX or stats["ink_ratio"] >= DARK_INK_RATIO_MIN
        has_contrast = stats["std_luma"] >= LOW_CONTRAST_STD_MIN
        if is_blank:
            issues.append("blank_or_near_white")
            _warn("blank_or_near_white", "image is (nearly) blank/white: no visible ink strokes detected")
        elif is_dark:
            issues.append("too_dark")
            _warn(
                "too_dark",
                "image is very dark overall; if this is a white-on-dark / inverted screenshot, provide a white-background dark-line sketch instead",
            )
        elif not has_contrast:
            issues.append("low_contrast")
            _warn("low_contrast", f"luma std {stats['std_luma']} is below {LOW_CONTRAST_STD_MIN}; strokes may be faint")

        if issues:
            verdict = "poor"
        elif warnings:
            verdict = "warning"
        else:
            verdict = "ok"
        quality = {
            "status": "analyzed",
            "backend": info.get("backend"),
            "width_px": stats["width_px"],
            "height_px": stats["height_px"],
            "pixels": stats["pixels"],
            "mean_luma": stats["mean_luma"],
            "std_luma": stats["std_luma"],
            "min_luma": stats["min_luma"],
            "max_luma": stats["max_luma"],
            "ink_ratio": stats["ink_ratio"],
            "nonwhite_ratio": stats["nonwhite_ratio"],
            "laplacian_variance": lap_var,
            "verdict": verdict,
            "issues": issues,
            "checks": {
                "not_blank": not is_blank,
                "not_too_dark": not is_dark,
                "has_contrast": bool(has_contrast),
            },
            "thresholds": _thresholds(),
            "note": "亮度/对比度/空白/过暗为阈值型启发式检查；不识别任何尺寸、文字或线条语义。",
        }
        status = "checked"

    return {
        "status": status,
        "file": meta,
        "resolution": {
            "width_px": width_px,
            "height_px": height_px,
            "min_side_px": min_side,
            "max_side_px": max_side,
            "megapixels": round(width_px * height_px / 1_000_000.0, 4),
            "aspect_ratio": aspect,
        },
        "quality": quality,
        "warnings": warnings,
        "has_warnings": bool(warnings),
        "clarification": {
            "notice": SKETCH_NOTICE,
            "questions": list(CLARIFICATION_QUESTIONS),
            "suggested_next_step": "ask_user_for_key_dimensions_or_run_interactive_clarification",
            "is_exact_dimension_source": False,
        },
        "dimension_recognition": {
            "executed": False,
            "backend_connected": False,
            "reason": DIMENSION_RECOGNITION_REASON,
            "note": "未执行任何尺寸/文字/OCR 识别，也未生成 PartSpec 或 3D 几何。",
        },
        "vlm_connected": False,
        "geometry_generated": False,
        "notes": [
            "手绘草图含非精确尺寸：本接口只做质量预检，所有数值须由用户确认或经互动澄清补齐。",
            "上传字节只在内存中校验与统计，不落盘、不保留原图字节，响应不含服务端路径。",
        ],
    }


__all__ = [
    "BLANK_INK_RATIO_MAX",
    "BLANK_STD_MAX",
    "CLARIFICATION_QUESTIONS",
    "DARK_INK_RATIO_MIN",
    "DARK_MEAN_MAX",
    "DEFAULT_MAX_SKETCH_BYTES",
    "DIMENSION_RECOGNITION_REASON",
    "LOW_CONTRAST_STD_MIN",
    "LOW_RES_SKETCH_SIDE_PX",
    "MIN_SKETCH_SIDE_PX",
    "SKETCH_NOTICE",
    "preflight_sketch",
]
