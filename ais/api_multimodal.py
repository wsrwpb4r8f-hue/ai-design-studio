"""HTTP API for C1 multimodal input intake.

Mounted by ``ais.server.create_app`` under ``/api/v2/intake`` (3 added lines):

  GET  /api/v2/intake/capabilities   honest probe of PDF / multi-view / sketch / voice capabilities
  POST /api/v2/intake/pdf            PDF engineering drawing: validate -> pre-scan -> security check
                                     -> rasterize selected page(s) to PNG when a local renderer exists
                                     (503 ``status="unavailable"`` with ``reasons`` when it does not)
  POST /api/v2/intake/multiview      2-6 view image bundle validation -> structured MultiViewBundle
                                     (``reconstruction_status="not_executed"``, ``multi_view_vlm_connected=false``)
  POST /api/v2/intake/sketch         hand-drawn sketch quality pre-flight + clarification advice
                                     (no dimension recognition)

All endpoints are zero-key and zero-outbound: no LLM/VLM/speech API is called,
no external binary is spawned and nothing is written to disk.  Existing
``/api/v2/drawing/*`` endpoints and the ``AIS_ENABLE_LIVE_VLM`` semantics are
untouched.
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any, Mapping

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile

from ais.api_v2_contract import MAX_UPLOAD_BYTES
from ais.intake import multimodal as intake
from ais.intake import multiview as _mv
from ais.intake import pdf_intake as _pdf
from ais.intake.errors import IntakeError

MODULE_NAME = "multimodal_intake"
ROUTER_PREFIX = "/api/v2/intake"

MULTIPART_ENCODING = "multipart/form-data"
JSON_ENCODING = "application/json"

_MAX_FORM_FILES = 8
_MAX_FORM_FIELDS = 16


# --------------------------------------------------------------------------- #
# Response / parsing helpers
# --------------------------------------------------------------------------- #
def _error(status_code: int, code: str, message: str, *, top: dict[str, Any] | None = None, **details: Any) -> JSONResponse:
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error.update(details)
    body: dict[str, Any] = {"ok": False, "module": MODULE_NAME, "error": error}
    if top:
        for key, value in top.items():
            body.setdefault(key, value)
    return JSONResponse(status_code=int(status_code), content=body)


def _intake_error(exc: IntakeError, *, top: dict[str, Any] | None = None) -> JSONResponse:
    return _error(exc.status_code, exc.code, exc.message, top=top, **exc.details)


def _success(payload: dict[str, Any], status_code: int = 200) -> JSONResponse:
    body: dict[str, Any] = {"ok": True, "module": MODULE_NAME}
    for key, value in payload.items():
        body.setdefault(key, value)
    return JSONResponse(status_code=int(status_code), content=body)


def _media_type(request: Request) -> str:
    return (request.headers.get("content-type") or "").split(";")[0].strip().lower()


def _truthy(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _bounded_state_int(request: Request, attr: str, default: int, ceiling: int) -> int:
    value = getattr(request.app.state, attr, None)
    try:
        n = int(value) if value is not None else int(default)
    except (TypeError, ValueError):
        n = int(default)
    return max(1, min(n, int(ceiling)))


def _max_upload_bytes(request: Request) -> int:
    return _bounded_state_int(request, "intake_max_upload_bytes", MAX_UPLOAD_BYTES, MAX_UPLOAD_BYTES)


def _max_bundle_bytes(request: Request) -> int:
    return _bounded_state_int(
        request, "intake_max_bundle_bytes", _mv.DEFAULT_MAX_TOTAL_BYTES, _mv.DEFAULT_MAX_TOTAL_BYTES
    )


def _check_request_media(request: Request) -> str:
    media = _media_type(request)
    if media not in (MULTIPART_ENCODING, JSON_ENCODING):
        raise IntakeError(
            415,
            "UNSUPPORTED_REQUEST_CONTENT_TYPE",
            "request Content-Type must be multipart/form-data or application/json",
            received_content_type=media or None,
        )
    return media


async def _read_form(request: Request):
    try:
        return await request.form(max_files=_MAX_FORM_FILES, max_fields=_MAX_FORM_FIELDS)
    except Exception as exc:
        raise IntakeError(400, "INVALID_MULTIPART", f"cannot parse multipart form: {type(exc).__name__}") from None


async def _read_json_object(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except Exception as exc:
        raise IntakeError(400, "INVALID_JSON", f"request body is not valid JSON: {type(exc).__name__}") from None
    if not isinstance(payload, Mapping):
        raise IntakeError(400, "INVALID_JSON", "request body must be a JSON object")
    return dict(payload)


def _split_form(form: Any) -> tuple[list[tuple[str, UploadFile]], dict[str, str]]:
    files: list[tuple[str, UploadFile]] = []
    texts: dict[str, str] = {}
    for key, value in form.multi_items():
        if isinstance(value, UploadFile):
            files.append((key, value))
        else:
            texts[key] = value if isinstance(value, str) else str(value)
    return files, texts


def _single_upload(files: list[tuple[str, UploadFile]], expected: str = "file") -> UploadFile:
    wrong = sorted({key for key, _ in files if key != expected})
    if wrong:
        raise IntakeError(
            422,
            "UNKNOWN_FILE_FIELD",
            f"file parts must use the field name {expected!r}; got {wrong[0]!r}",
            field=wrong[0],
        )
    parts = [value for key, value in files if key == expected]
    if not parts:
        raise IntakeError(422, "MISSING_FILE_FIELD", f"multipart upload must include one {expected!r} field")
    if len(parts) > 1:
        raise IntakeError(422, "INVALID_REQUEST", f"exactly one {expected!r} file part is allowed", file_parts=len(parts))
    return parts[0]


async def _read_upload(upload: UploadFile, max_bytes: int) -> bytes:
    return bytes(await upload.read(int(max_bytes) + 1))


def _decode_base64_field(value: Any, field_name: str, max_bytes: int) -> bytes:
    if not isinstance(value, str):
        raise IntakeError(400, "INVALID_BASE64", f"{field_name} must be a string of standard base64")
    text = value.strip()
    if text.lower().startswith("data:"):
        raise IntakeError(400, "INVALID_BASE64", f"{field_name} must not carry a data: prefix; send raw standard base64")
    if not text:
        return b""
    max_chars = ((int(max_bytes) + 2) // 3) * 4 + 4
    if len(text) > max_chars:
        raise IntakeError(
            413,
            "FILE_TOO_LARGE",
            f"{field_name} payload is too large; max upload is {int(max_bytes)} bytes",
            max_upload_bytes=int(max_bytes),
        )
    if any(ch.isspace() for ch in text):
        raise IntakeError(400, "INVALID_BASE64", f"{field_name} must not contain whitespace or newlines")
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise IntakeError(400, "INVALID_BASE64", f"{field_name} is not valid standard base64") from None


def _parse_dpi_value(raw: Any) -> int:
    if raw is None or raw == "":
        return _pdf.DEFAULT_PDF_DPI
    if isinstance(raw, bool):
        raise IntakeError(422, "INVALID_DPI", "dpi must be an integer between 72 and 300")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float) and raw.is_integer():
        return int(raw)
    if isinstance(raw, str) and raw.strip().lstrip("+").isdigit():
        return int(raw.strip())
    raise IntakeError(422, "INVALID_DPI", "dpi must be an integer between 72 and 300", received=str(raw)[:24])


def _parse_roles_field(raw: Any, count: int) -> list[Any]:
    if raw is None or raw == "":
        return [None] * count
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return [None] * count
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError:
                raise IntakeError(422, "INVALID_ROLES", "roles must be a JSON array or a comma-separated list") from None
            if not isinstance(parsed, list):
                raise IntakeError(422, "INVALID_ROLES", "roles must be a JSON array or a comma-separated list")
            roles = parsed
        else:
            roles = [part.strip() for part in text.split(",")]
    elif isinstance(raw, list):
        roles = raw
    else:
        raise IntakeError(422, "INVALID_ROLES", "roles must be a JSON array or a comma-separated list")
    if len(roles) != count:
        raise IntakeError(
            422,
            "ROLE_COUNT_MISMATCH",
            f"roles has {len(roles)} entries but {count} image(s) were uploaded",
            roles_count=len(roles),
            view_count=count,
        )
    out: list[Any] = []
    for role in roles:
        if role is None or (isinstance(role, str) and not role.strip()):
            out.append(None)
        else:
            out.append(role)
    return out


# --------------------------------------------------------------------------- #
# Router
# --------------------------------------------------------------------------- #
def build_multimodal_router() -> APIRouter:
    api = APIRouter(prefix=ROUTER_PREFIX, tags=["multimodal-intake"])

    # ------------------------------------------------------------ capabilities
    @api.get("/capabilities")
    def get_capabilities(request: Request) -> JSONResponse:
        caps = intake.intake_capabilities()
        caps["server_limits"] = {
            "max_upload_bytes": _max_upload_bytes(request),
            "max_bundle_bytes": _max_bundle_bytes(request),
            "hard_max_upload_bytes": MAX_UPLOAD_BYTES,
        }
        return _success(caps)

    # --------------------------------------------------------------------- pdf
    @api.post("/pdf")
    async def post_pdf(request: Request) -> JSONResponse:
        max_bytes = _max_upload_bytes(request)
        try:
            media = _check_request_media(request)
            if media == MULTIPART_ENCODING:
                form = await _read_form(request)
                try:
                    files, texts = _split_form(form)
                    upload = _single_upload(files, "file")
                    filename = getattr(upload, "filename", None)
                    content_type = getattr(upload, "content_type", None)
                    raw = await _read_upload(upload, max_bytes)
                    pages = texts.get("pages")
                    dpi = _parse_dpi_value(texts.get("dpi"))
                    include_png = _truthy(texts.get("include_png"), False)
                    extract_text = _truthy(texts.get("extract_text"), True)
                finally:
                    await form.close()
            else:
                payload = await _read_json_object(request)
                filename = payload.get("filename")
                content_type = payload.get("content_type")
                raw = _decode_base64_field(payload.get("pdf_base64"), "pdf_base64", max_bytes)
                pages = payload.get("pages")
                dpi = _parse_dpi_value(payload.get("dpi"))
                include_png = _truthy(payload.get("include_png") if "include_png" in payload else None, False)
                extract_text = _truthy(
                    payload.get("extract_text") if "extract_text" in payload else None, True
                )
            result = intake.intake_pdf(
                raw,
                filename=filename,
                content_type=content_type,
                pages=pages,
                dpi=dpi,
                include_png=include_png,
                extract_text=extract_text,
                max_upload_bytes=max_bytes,
            )
        except IntakeError as exc:
            return _intake_error(exc)
        if result.get("status") == "unavailable":
            body: dict[str, Any] = {
                "ok": False,
                "module": MODULE_NAME,
                "status": "unavailable",
                "error": {
                    "code": "PDF_RENDERER_UNAVAILABLE",
                    "message": (
                        "no local PDF renderer is available in this process; only an honest "
                        "metadata/pre-scan result is returned and no page image was produced"
                    ),
                    "reasons": list(result.get("reasons") or []),
                },
            }
            for key, value in result.items():
                body.setdefault(key, value)
            body["status"] = "unavailable"
            return JSONResponse(status_code=503, content=body)
        return _success(result)

    # ---------------------------------------------------------------- multiview
    @api.post("/multiview")
    async def post_multiview(request: Request) -> JSONResponse:
        max_view = _max_upload_bytes(request)
        max_total = _max_bundle_bytes(request)
        try:
            media = _check_request_media(request)
            if media == MULTIPART_ENCODING:
                form = await _read_form(request)
                try:
                    files, texts = _split_form(form)
                    wrong = sorted({key for key, _ in files if key not in ("file", "files")})
                    if wrong:
                        raise IntakeError(
                            422,
                            "UNKNOWN_FILE_FIELD",
                            f"file parts must use the field name 'file' or 'files'; got {wrong[0]!r}",
                            field=wrong[0],
                        )
                    parts = [value for _, value in files]
                    if len(parts) < _mv.MIN_VIEWS:
                        raise IntakeError(
                            422,
                            "TOO_FEW_VIEWS",
                            f"multi-view intake requires between {_mv.MIN_VIEWS} and {_mv.MAX_VIEWS} images; got {len(parts)}",
                            view_count=len(parts),
                            min_views=_mv.MIN_VIEWS,
                            max_views=_mv.MAX_VIEWS,
                        )
                    roles = _parse_roles_field(texts.get("roles"), len(parts))
                    views: list[dict[str, Any]] = []
                    for i, upload in enumerate(parts):
                        raw = await _read_upload(upload, max_view)
                        views.append(
                            {
                                "filename": getattr(upload, "filename", None),
                                "content_type": getattr(upload, "content_type", None),
                                "raw": raw,
                                "role": roles[i],
                            }
                        )
                finally:
                    await form.close()
            else:
                payload = await _read_json_object(request)
                items = payload.get("views")
                if not isinstance(items, list):
                    raise IntakeError(
                        422,
                        "INVALID_REQUEST",
                        "JSON body must contain a 'views' array of {filename, content_type, image_base64, role?}",
                    )
                views = []
                for i, item in enumerate(items):
                    if not isinstance(item, Mapping):
                        raise IntakeError(422, "INVALID_REQUEST", f"views[{i}] must be an object")
                    raw = _decode_base64_field(item.get("image_base64"), f"views[{i}].image_base64", max_view)
                    views.append(
                        {
                            "filename": item.get("filename"),
                            "content_type": item.get("content_type"),
                            "raw": raw,
                            "role": item.get("role"),
                        }
                    )
            bundle = intake.build_multi_view_bundle(views, max_view_bytes=max_view, max_total_bytes=max_total)
        except IntakeError as exc:
            return _intake_error(exc)
        return _success(bundle.to_dict())

    # ------------------------------------------------------------------ sketch
    @api.post("/sketch")
    async def post_sketch(request: Request) -> JSONResponse:
        max_bytes = _max_upload_bytes(request)
        try:
            media = _check_request_media(request)
            if media == MULTIPART_ENCODING:
                form = await _read_form(request)
                try:
                    files, _texts = _split_form(form)
                    upload = _single_upload(files, "file")
                    filename = getattr(upload, "filename", None)
                    content_type = getattr(upload, "content_type", None)
                    raw = await _read_upload(upload, max_bytes)
                finally:
                    await form.close()
            else:
                payload = await _read_json_object(request)
                filename = payload.get("filename")
                content_type = payload.get("content_type")
                raw = _decode_base64_field(payload.get("image_base64"), "image_base64", max_bytes)
            result = intake.preflight_sketch(raw, filename=filename, content_type=content_type, max_upload_bytes=max_bytes)
        except IntakeError as exc:
            return _intake_error(exc)
        return _success(result)

    return api


__all__ = [
    "JSON_ENCODING",
    "MODULE_NAME",
    "MULTIPART_ENCODING",
    "ROUTER_PREFIX",
    "build_multimodal_router",
]
