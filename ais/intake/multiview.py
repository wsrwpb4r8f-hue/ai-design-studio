"""Multi-view image bundle intake (C1): 2-6 views -> structured, honest ``MultiViewBundle``.

Only real, local checks are performed: upload validation (basename / extension /
MIME / magic via the shared v2 upload validator), header-derived pixel dimensions,
pixel budget, SHA-256 de-duplication, aspect-ratio and heuristic sharpness
(Laplacian variance) checks.  **No multi-view VLM reconstruction is wired**: the
bundle always reports ``reconstruction_status="not_executed"`` and
``multi_view_vlm_connected=false`` and never fabricates 3D geometry.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from ais.api_v2_contract import UploadValidationError, validate_image_upload_bytes
from ais.intake.common import from_upload_validation_error, sha256_hex
from ais.intake.errors import IntakeError
from ais.intake.image_probe import (
    decode_luma,
    laplacian_variance,
    luma_stats,
    parse_image_dimensions,
)

BUNDLE_VERSION = "multiview-intake-v1"

MIN_VIEWS = 2
MAX_VIEWS = 6

VIEW_ROLES: tuple[str, ...] = ("front", "top", "right", "iso", "left", "back", "unspecified")
NAMED_VIEW_ROLES: tuple[str, ...] = ("front", "top", "right", "iso", "left", "back")
DEFAULT_VIEW_ROLE = "unspecified"
COMMON_ORTHOGRAPHIC_ROLES: tuple[str, ...] = ("front", "top", "right")

MIN_VIEW_SIDE_PX = 64
LOW_RES_VIEW_SIDE_PX = 256
MAX_VIEW_SIDE_PX = 16384
MAX_VIEW_PIXELS = 40_000_000
UNUSUAL_ASPECT_RATIO = 4.0
SHARPNESS_BLUR_THRESHOLD = 30.0

DEFAULT_MAX_VIEW_BYTES = 10 * 1024 * 1024  # per view
DEFAULT_MAX_TOTAL_BYTES = 40 * 1024 * 1024  # whole bundle

RECONSTRUCTION_NOT_EXECUTED = "not_executed"
REASON_MULTIVIEW_VLM_NOT_CONNECTED = "multi_view_vlm_not_connected"


@dataclass
class MultiViewBundle:
    """Structured multi-view input bundle (input validation only, no reconstruction)."""

    bundle_version: str
    bundle_id: str
    view_count: int
    views: list[dict[str, Any]]
    roles_present: list[str]
    missing_common_roles: list[str]
    warnings: list[dict[str, Any]]
    checks: dict[str, bool]
    hard_checks_passed: bool
    all_checks_passed: bool
    has_warnings: bool
    reconstruction_status: str = RECONSTRUCTION_NOT_EXECUTED
    multi_view_vlm_connected: bool = False
    geometry_generated: bool = False
    reconstruction_reasons: list[str] = field(default_factory=lambda: [REASON_MULTIVIEW_VLM_NOT_CONNECTED])
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_view_role(role: Any) -> str:
    """Normalize a requested view role; empty/None becomes ``unspecified``; unknown roles are rejected."""
    if role is None:
        return DEFAULT_VIEW_ROLE
    if not isinstance(role, str):
        raise IntakeError(
            422,
            "INVALID_VIEW_ROLE",
            "view role must be a string",
            allowed_roles=list(VIEW_ROLES),
        )
    value = role.strip().lower()
    if not value:
        return DEFAULT_VIEW_ROLE
    if value not in VIEW_ROLES:
        raise IntakeError(
            422,
            "INVALID_VIEW_ROLE",
            f"view role {value!r} is not allowed; allowed: {', '.join(VIEW_ROLES)}",
            role=value,
            allowed_roles=list(VIEW_ROLES),
        )
    return value


def _validate_view_upload(view: dict[str, Any], index: int, max_view_bytes: int) -> dict[str, Any]:
    if not isinstance(view, dict):
        raise IntakeError(422, "INVALID_REQUEST", f"views[{index}] must be an object")
    raw = view.get("raw")
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise IntakeError(422, "INVALID_REQUEST", f"views[{index}] is missing raw image bytes")
    try:
        meta = validate_image_upload_bytes(
            view.get("filename"),
            view.get("content_type"),
            bytes(raw),
            max_upload_bytes=max_view_bytes,
        )
    except UploadValidationError as exc:
        err = from_upload_validation_error(exc)
        raise IntakeError(
            err.status_code,
            err.code,
            err.message,
            view_index=index + 1,
            **err.details,
        ) from None
    return meta


def build_multi_view_bundle(
    views: list[dict[str, Any]],
    *,
    max_view_bytes: int = DEFAULT_MAX_VIEW_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
) -> MultiViewBundle:
    """Validate 2-6 view images and return a structured :class:`MultiViewBundle`.

    Each item of ``views`` is ``{"filename", "content_type", "raw": bytes, "role"?}``.
    Raises :class:`IntakeError` on any hard validation failure (count, role, magic,
    size, resolution, duplicate content); soft quality concerns become warnings.
    """
    if not isinstance(views, (list, tuple)):
        raise IntakeError(422, "INVALID_REQUEST", "views must be a list")
    count = len(views)
    if count < MIN_VIEWS:
        raise IntakeError(
            422,
            "TOO_FEW_VIEWS",
            f"multi-view intake requires between {MIN_VIEWS} and {MAX_VIEWS} images; got {count}",
            view_count=count,
            min_views=MIN_VIEWS,
            max_views=MAX_VIEWS,
        )
    if count > MAX_VIEWS:
        raise IntakeError(
            422,
            "TOO_MANY_VIEWS",
            f"multi-view intake requires between {MIN_VIEWS} and {MAX_VIEWS} images; got {count}",
            view_count=count,
            min_views=MIN_VIEWS,
            max_views=MAX_VIEWS,
        )
    total_bytes = 0
    for i, view in enumerate(views):
        raw = view.get("raw") if isinstance(view, dict) else None
        if isinstance(raw, (bytes, bytearray, memoryview)):
            total_bytes += len(raw)
    if total_bytes > int(max_total_bytes):
        raise IntakeError(
            413,
            "BUNDLE_TOO_LARGE",
            f"multi-view bundle is {total_bytes} bytes; max total is {int(max_total_bytes)} bytes",
            max_total_bytes=int(max_total_bytes),
            received_bytes=total_bytes,
        )

    prepared: list[dict[str, Any]] = []
    seen_sha: dict[str, list[int]] = {}
    seen_role: dict[str, list[int]] = {}
    for i, view in enumerate(views):
        meta = _validate_view_upload(view, i, int(max_view_bytes))
        role = normalize_view_role(view.get("role"))
        raw_bytes = bytes(view["raw"])
        mime = meta["magic_signature"]
        dims = parse_image_dimensions(raw_bytes, mime)
        if dims is None:
            raise IntakeError(
                422,
                "IMAGE_HEADER_UNREADABLE",
                f"cannot read {mime} pixel dimensions from view {i + 1}",
                view_index=i + 1,
                role=role,
                detected_content_type=mime,
            )
        width_px, height_px = dims
        min_side = min(width_px, height_px)
        max_side = max(width_px, height_px)
        if min_side < MIN_VIEW_SIDE_PX:
            raise IntakeError(
                422,
                "IMAGE_RESOLUTION_TOO_LOW",
                f"view {i + 1} is {width_px}x{height_px} px; the short side must be >= {MIN_VIEW_SIDE_PX} px",
                view_index=i + 1,
                role=role,
                width_px=width_px,
                height_px=height_px,
                min_side_px=MIN_VIEW_SIDE_PX,
            )
        if max_side > MAX_VIEW_SIDE_PX:
            raise IntakeError(
                422,
                "IMAGE_RESOLUTION_TOO_LARGE",
                f"view {i + 1} is {width_px}x{height_px} px; the long side must be <= {MAX_VIEW_SIDE_PX} px",
                view_index=i + 1,
                role=role,
                width_px=width_px,
                height_px=height_px,
                max_side_px=MAX_VIEW_SIDE_PX,
            )
        if width_px * height_px > MAX_VIEW_PIXELS:
            raise IntakeError(
                422,
                "IMAGE_PIXEL_BUDGET_EXCEEDED",
                f"view {i + 1} has {width_px * height_px} pixels (max {MAX_VIEW_PIXELS})",
                view_index=i + 1,
                role=role,
                width_px=width_px,
                height_px=height_px,
                max_pixels=MAX_VIEW_PIXELS,
            )
        seen_sha.setdefault(meta["sha256"], []).append(i)
        if role != DEFAULT_VIEW_ROLE:
            seen_role.setdefault(role, []).append(i)
        prepared.append(
            {
                "index": i,
                "meta": meta,
                "role": role,
                "raw": raw_bytes,
                "mime": mime,
                "width_px": width_px,
                "height_px": height_px,
            }
        )

    duplicates = [
        {
            "sha256": digest,
            "view_indices": [j + 1 for j in idxs],
            "roles": [prepared[j]["role"] for j in idxs],
        }
        for digest, idxs in seen_sha.items()
        if len(idxs) > 1
    ]
    if duplicates:
        raise IntakeError(
            422,
            "DUPLICATE_IMAGE_CONTENT",
            "the same image bytes were uploaded more than once as different views",
            duplicates=duplicates,
        )

    duplicate_roles = {role: [j + 1 for j in idxs] for role, idxs in seen_role.items() if len(idxs) > 1}
    if duplicate_roles:
        role, idxs = next(iter(duplicate_roles.items()))
        raise IntakeError(
            422,
            "DUPLICATE_VIEW_ROLE",
            f"view role {role!r} is assigned to more than one image",
            role=role,
            view_indices=idxs,
            duplicates=duplicate_roles,
            allowed_roles=list(VIEW_ROLES),
        )

    native_warnings: list[dict[str, Any]] = []
    views_out: list[dict[str, Any]] = []
    sharpness_evaluated_all = True
    sharpness_ok_all = True
    for item in prepared:
        i = item["index"]
        meta = item["meta"]
        role = item["role"]
        width_px, height_px = item["width_px"], item["height_px"]
        min_side = min(width_px, height_px)
        aspect = round(width_px / height_px, 4)
        view_warnings: list[str] = []
        view_id = f"view_{i + 1}"

        def _warn(code: str, message: str) -> None:
            view_warnings.append(code)
            native_warnings.append(
                {
                    "code": code,
                    "view_index": i + 1,
                    "view_id": view_id,
                    "role": role,
                    "message": message,
                }
            )

        if min_side < LOW_RES_VIEW_SIDE_PX:
            _warn(
                "low_resolution",
                f"short side is {min_side} px (< {LOW_RES_VIEW_SIDE_PX} px recommended for multi-view use)",
            )
        if aspect > UNUSUAL_ASPECT_RATIO or aspect < 1.0 / UNUSUAL_ASPECT_RATIO:
            _warn(
                "unusual_aspect_ratio",
                f"aspect ratio {aspect} is outside {1.0 / UNUSUAL_ASPECT_RATIO:.2f}..{UNUSUAL_ASPECT_RATIO:.2f}",
            )

        luma, info = decode_luma(item["raw"], item["mime"])
        if luma is None:
            sharpness_evaluated_all = False
            sharpness = {
                "status": "not_evaluated",
                "method": "laplacian_variance",
                "reason": info.get("reason"),
                "detail": info.get("detail"),
            }
            _warn(
                "sharpness_not_evaluated",
                f"pixel analysis unavailable for this view ({info.get('reason')})",
            )
        else:
            stats = luma_stats(luma)
            lap_var = laplacian_variance(luma)
            level = "ok" if lap_var >= SHARPNESS_BLUR_THRESHOLD else "possibly_blurry"
            sharpness = {
                "status": "estimated",
                "method": "laplacian_variance",
                "backend": info.get("backend"),
                "laplacian_variance": lap_var,
                "threshold_blurry": SHARPNESS_BLUR_THRESHOLD,
                "level": level,
                "mean_luma": stats["mean_luma"],
                "std_luma": stats["std_luma"],
                "note": "启发式清晰度估计（拉普拉斯方差），仅作告警参考，不是绝对清晰度判定。",
            }
            if level != "ok":
                sharpness_ok_all = False
                _warn(
                    "possibly_blurry",
                    f"heuristic sharpness {lap_var} is below {SHARPNESS_BLUR_THRESHOLD} (possibly blurry / low detail)",
                )

        views_out.append(
            {
                "view_id": view_id,
                "index": i + 1,
                "role": role,
                "filename": meta["filename"],
                "extension": meta["extension"],
                "content_type": meta["content_type"],
                "size_bytes": meta["size_bytes"],
                "sha256": meta["sha256"],
                "magic_verified": True,
                "magic_signature": item["mime"],
                "width_px": width_px,
                "height_px": height_px,
                "min_side_px": min_side,
                "megapixels": round(width_px * height_px / 1_000_000.0, 4),
                "aspect_ratio": aspect,
                "sharpness": sharpness,
                "warnings": view_warnings,
                "stored_on_disk": False,
                "raw_bytes_retained": False,
            }
        )

    roles_present: list[str] = []
    for item in prepared:
        if item["role"] not in roles_present:
            roles_present.append(item["role"])
    missing_common = [r for r in COMMON_ORTHOGRAPHIC_ROLES if r not in roles_present]

    hard_checks = {
        "view_count_within_range": True,
        "roles_valid": True,
        "unique_image_content": True,
        "magic_and_mime_verified": True,
        "resolution_within_limits": True,
    }
    checks = {
        **hard_checks,
        "sharpness_evaluated_for_all_views": bool(sharpness_evaluated_all),
        "sharpness_ok_for_all_evaluated": bool(sharpness_ok_all),
        "no_warnings": len(native_warnings) == 0,
    }
    bundle_id = sha256_hex(
        "|".join(f"{v['role']}:{v['sha256']}" for v in views_out).encode("ascii")
    )
    notes = [
        "已校验：张数 2–6、角色合法（front/top/right/left/back/iso/unspecified）且具名角色无重复、"
        "格式魔数与扩展名/MIME 一致（PNG/JPEG/WebP）、单张与总大小上限、像素上限、SHA-256 去重、尺寸与长宽比。",
        "未接入多视图 VLM 重建：reconstruction_status=not_executed，multi_view_vlm_connected=false；"
        "本包不包含任何 3D 几何、相机标定、位姿估计或点云结果。",
        "清晰度为启发式估计（拉普拉斯方差）：低于阈值仅告警；像素分析后端不可用时如实标 sharpness_not_evaluated。",
        "上传字节只在内存中校验与统计，不落盘、不保留原图字节，响应不含服务端路径。",
    ]
    return MultiViewBundle(
        bundle_version=BUNDLE_VERSION,
        bundle_id=bundle_id,
        view_count=count,
        views=views_out,
        roles_present=roles_present,
        missing_common_roles=missing_common,
        warnings=native_warnings,
        checks=checks,
        hard_checks_passed=all(hard_checks.values()),
        all_checks_passed=all(checks.values()),
        has_warnings=bool(native_warnings),
        notes=notes,
    )


__all__ = [
    "BUNDLE_VERSION",
    "DEFAULT_MAX_TOTAL_BYTES",
    "DEFAULT_MAX_VIEW_BYTES",
    "DEFAULT_VIEW_ROLE",
    "LOW_RES_VIEW_SIDE_PX",
    "MAX_VIEWS",
    "MAX_VIEW_PIXELS",
    "MAX_VIEW_SIDE_PX",
    "MIN_VIEWS",
    "MIN_VIEW_SIDE_PX",
    "MultiViewBundle",
    "NAMED_VIEW_ROLES",
    "RECONSTRUCTION_NOT_EXECUTED",
    "REASON_MULTIVIEW_VLM_NOT_CONNECTED",
    "SHARPNESS_BLUR_THRESHOLD",
    "VIEW_ROLES",
    "build_multi_view_bundle",
    "normalize_view_role",
]
