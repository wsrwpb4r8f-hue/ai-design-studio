"""HTTP API for the drawing -> PartSpec -> clarification -> 3D pipeline.

Mounted by ``ais.server.create_app`` under ``/api/v2/drawing``:

  GET  /api/v2/drawing/contract                pipeline / mock contract metadata
  POST /api/v2/drawing/extract                 upload drawing -> adapter -> v2 check
                                               -> safe_gate -> drawing_to_spec
                                               -> (ready: validate_spec + build123d 3D)
                                               -> (not ready: clarification controls)
  POST /api/v2/drawing/clarify                 answers -> clarification_session.apply_answers()
                                               -> real build123d 3D when complete
  GET  /api/v2/drawing/sessions/{session_id}   read back the latest session result

The endpoint is **zero external LLM/VLM calls in ``replay``/``mock``** (the
default request mode stays ``replay``).  ``live`` is authorized by default on
the server (``enable_live_vlm`` defaults to True; disable with
``enable_live_vlm=False`` or ``AIS_ENABLE_LIVE_VLM=0/false/off`` to get 403
``LIVE_VLM_NOT_AUTHORIZED``) but still fails closed with 503
``LIVE_VLM_NOT_CONFIGURED`` unless a local VLM key/provider exists
(``GEMINI_API_KEY`` or an injected provider).

Existing endpoints in ``ais.server`` / ``ais.api_v2_contract`` are untouched.
"""

from __future__ import annotations

import base64
import json
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ais.api_v2_contract import (
    MAX_UPLOAD_BYTES,
    UploadValidationError,
    validate_image_upload,
    validate_image_upload_bytes,
)
from ais.llm.vlm_client import VLMInvalidImageError
from ais.pipeline.drawing_intake import (
    DrawingIntakeAdapter,
    DrawingIntakeError,
    InvalidMockPredictionError,
    drawing_intake_contract,
    prepare_record,
    run_clarification,
    run_drawing_pipeline,
)

MULTIPART_ENCODING = "multipart/form-data"
JSON_ENCODING = "application/json"


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _error(status_code: int, code: str, message: str, **extra: Any) -> JSONResponse:
    body: dict[str, Any] = {"ok": False, "error": {"code": code, "message": message}}
    if extra:
        body["error"].update(extra)
    return JSONResponse(status_code=status_code, content=body)


@dataclass
class DrawingSession:
    session_id: str
    created_at: str
    updated_at: str
    mode: str
    source: str
    image: dict[str, Any]
    image_id: str
    prediction: dict[str, Any]
    record: dict[str, Any] | None
    status: str
    safe_gate_blocked: bool
    last_result: dict[str, Any] = field(default_factory=dict)
    clarification_rounds: int = 0

    def summary(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "mode": self.mode,
            "source": self.source,
            "image_id": self.image_id,
            "image": self.image,
            "status": self.status,
            "safe_gate_blocked": self.safe_gate_blocked,
            "clarification_rounds": self.clarification_rounds,
        }


class DrawingSessionStore:
    """In-memory session store (process-local, like the W4 contract store)."""

    def __init__(self) -> None:
        self._items: dict[str, DrawingSession] = {}
        self._lock = threading.Lock()

    def add(self, session: DrawingSession) -> None:
        with self._lock:
            self._items[session.session_id] = session

    def get(self, session_id: str) -> DrawingSession | None:
        with self._lock:
            return self._items.get(session_id)

    def delete(self, session_id: str) -> bool:
        with self._lock:
            return self._items.pop(session_id, None) is not None

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


class ClarifyIn(BaseModel):
    session_id: str = Field(min_length=1, max_length=120)
    answers: dict[str, Any] = Field(default_factory=dict)
    build: bool = True
    include_stl: bool = True


def _adapter(request: Request) -> DrawingIntakeAdapter:
    adapter = getattr(request.app.state, "drawing_adapter", None)
    if adapter is None:
        adapter = DrawingIntakeAdapter()
        request.app.state.drawing_adapter = adapter
    return adapter


def _store(request: Request) -> DrawingSessionStore:
    store = getattr(request.app.state, "drawing_store", None)
    if store is None:
        store = DrawingSessionStore()
        request.app.state.drawing_store = store
    return store


def _sandbox_config(request: Request):
    settings = getattr(request.app.state, "settings", None)
    return getattr(settings, "sandbox", None) if settings is not None else None


def _max_upload_bytes(request: Request) -> int:
    v = getattr(request.app.state, "v2_max_upload_bytes", None) or getattr(
        request.app.state, "drawing_max_upload_bytes", None
    )
    try:
        n = int(v) if v is not None else MAX_UPLOAD_BYTES
    except (TypeError, ValueError):
        n = MAX_UPLOAD_BYTES
    return max(1, min(n, MAX_UPLOAD_BYTES))


def _media_type(request: Request) -> str:
    return (request.headers.get("content-type") or "").split(";")[0].strip().lower()


def _truthy(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


async def _parse_extract_request(
    request: Request, max_upload_bytes: int
) -> dict[str, Any]:
    """Return {raw, meta, mode, mock_prediction, build, include_stl} or raise UploadValidationError."""
    media = _media_type(request)
    if media == MULTIPART_ENCODING:
        try:
            form = await request.form()
        except Exception as exc:
            raise UploadValidationError(
                400, "INVALID_MULTIPART", f"cannot parse multipart form: {type(exc).__name__}"
            )
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise UploadValidationError(
                422,
                "MISSING_FILE_FIELD",
                "multipart upload must include exactly one 'file' field with the drawing image",
            )
        filename = getattr(upload, "filename", None)
        content_type = getattr(upload, "content_type", None)
        raw = bytes(await upload.read())
        meta = validate_image_upload_bytes(
            filename, content_type, raw, max_upload_bytes=max_upload_bytes
        )
        mode = form.get("mode")
        mock_raw = form.get("mock_prediction")
        repair_raw = form.get("repair_raw_prediction")
        build = _truthy(form.get("build"), True)
        include_stl = _truthy(form.get("include_stl"), True)
    elif media == JSON_ENCODING:
        try:
            payload = await request.json()
        except Exception as exc:
            raise UploadValidationError(
                400, "INVALID_JSON", f"request body is not valid JSON: {type(exc).__name__}"
            )
        if not isinstance(payload, Mapping):
            raise UploadValidationError(400, "INVALID_JSON", "request body must be a JSON object")
        meta = validate_image_upload(
            payload.get("filename"),
            payload.get("content_type"),
            payload.get("image_base64"),
            max_upload_bytes=max_upload_bytes,
        )
        raw = base64.b64decode(str(payload.get("image_base64") or "").strip(), validate=True)
        mode = payload.get("mode")
        mock_raw = payload.get("mock_prediction")
        repair_raw = payload.get("repair_raw_prediction")
        build = _truthy(payload.get("build") if "build" in payload else None, True)
        include_stl = _truthy(
            payload.get("include_stl") if "include_stl" in payload else None, True
        )
    else:
        raise UploadValidationError(
            415,
            "UNSUPPORTED_REQUEST_CONTENT_TYPE",
            "request Content-Type must be multipart/form-data (preferred) or application/json",
        )

    mock_prediction: Any = None
    if mock_raw is not None and mock_raw != "":
        if isinstance(mock_raw, str):
            try:
                mock_prediction = json.loads(mock_raw)
            except ValueError as exc:
                raise InvalidMockPredictionError(f"mock_prediction is not valid JSON: {exc}")
        elif isinstance(mock_raw, Mapping):
            mock_prediction = dict(mock_raw)
        else:
            raise InvalidMockPredictionError(
                "mock_prediction must be a JSON object or JSON string"
            )
    repair_raw_prediction: Any = None
    if repair_raw is not None and repair_raw != "":
        if isinstance(repair_raw, str):
            # Keep raw text verbatim (may intentionally be invalid JSON for repair tests).
            repair_raw_prediction = repair_raw
        elif isinstance(repair_raw, Mapping):
            repair_raw_prediction = dict(repair_raw)
        else:
            raise InvalidMockPredictionError(
                "repair_raw_prediction must be a JSON object or JSON string"
            )
    return {
        "raw": raw,
        "meta": meta,
        "mode": mode if isinstance(mode, str) and mode.strip() else None,
        "mock_prediction": mock_prediction,
        "repair_raw_prediction": repair_raw_prediction,
        "build": build,
        "include_stl": include_stl,
    }


def build_drawing_router() -> APIRouter:
    api = APIRouter(prefix="/api/v2/drawing", tags=["drawing-pipeline"])

    @api.get("/contract")
    def get_contract(request: Request) -> JSONResponse:
        adapter = _adapter(request)
        return JSONResponse(
            status_code=200,
            content=drawing_intake_contract(
                live_vlm_enabled=bool(adapter.live_opt_in()),
                default_mode=adapter.default_mode,
                live_vlm_enabled_by_default=bool(
                    getattr(request.app.state, "drawing_enable_live_vlm_default", False)
                ),
            ),
        )

    @api.post("/extract")
    async def extract_drawing(request: Request) -> JSONResponse:
        max_upload_bytes = _max_upload_bytes(request)
        try:
            parsed = await _parse_extract_request(request, max_upload_bytes)
        except UploadValidationError as exc:
            return _error(exc.status_code, exc.code, exc.message, **exc.details)
        except DrawingIntakeError as exc:
            return _error(exc.status_code, exc.code, str(exc), **exc.details)

        meta = parsed["meta"]
        adapter = _adapter(request)
        try:
            intake = adapter.extract(
                parsed["raw"],
                filename=meta["filename"],
                content_type=meta["content_type"],
                mode=parsed["mode"],
                mock_prediction=parsed["mock_prediction"],
                repair_raw_prediction=parsed["repair_raw_prediction"],
                image_meta=meta,
            )
        except DrawingIntakeError as exc:
            extra = dict(exc.details)
            if parsed["mode"]:
                extra.setdefault("mode", parsed["mode"])
            return _error(exc.status_code, exc.code, str(exc), **extra)
        except VLMInvalidImageError as exc:
            return _error(400, "INVALID_IMAGE", str(exc), rejection=getattr(exc, "rejection", None))

        try:
            result = run_drawing_pipeline(
                intake,
                build=parsed["build"],
                sandbox_config=_sandbox_config(request),
                include_stl=parsed["include_stl"],
            )
        except Exception as exc:  # pragma: no cover - defensive
            return _error(500, "PIPELINE_ERROR", f"{type(exc).__name__}: {exc}")

        sid = uuid.uuid4().hex
        now = _utcnow()
        record: dict[str, Any] | None = None
        if not result.get("safe_gate", {}).get("triggered"):
            try:
                record, _ = prepare_record(intake.prediction)
            except Exception:
                record = None
        session = DrawingSession(
            session_id=sid,
            created_at=now,
            updated_at=now,
            mode=result["mode"],
            source=result["source"],
            image=result["image"],
            image_id=result["image_id"],
            prediction=intake.prediction,
            record=record,
            status=result["status"],
            safe_gate_blocked=bool(result.get("safe_gate", {}).get("triggered")),
            last_result=result,
        )
        _store(request).add(session)
        body = dict(result)
        body.update(
            {
                "session_id": sid,
                "created_at": now,
                "updated_at": now,
                "real_vlm_connected": bool(result.get("real_vlm_connected", False)),
                "live_vlm_call": bool(result.get("live_vlm_call", False)),
            }
        )
        return JSONResponse(status_code=200, content=body)

    @api.post("/clarify")
    def clarify_drawing(payload: ClarifyIn, request: Request) -> JSONResponse:
        session = _store(request).get(payload.session_id)
        if session is None:
            return _error(404, "SESSION_NOT_FOUND", f"drawing session {payload.session_id!r} not found")
        if session.safe_gate_blocked:
            return _error(
                409,
                "SAFE_GATE_BLOCKED",
                "session is blocked by safe_gate; no clarification/build is possible for this prediction",
                session_id=session.session_id,
                status=session.status,
            )
        if session.record is None:
            return _error(
                409,
                "NO_PREDICTION_RECORD",
                "session has no prediction record to clarify",
                session_id=session.session_id,
                status=session.status,
            )
        try:
            outcome = run_clarification(
                session.record,
                payload.answers,
                build=payload.build,
                sandbox_config=_sandbox_config(request),
                include_stl=payload.include_stl,
            )
        except ValueError as exc:
            return _error(422, "INVALID_ANSWERS", str(exc), session_id=session.session_id)
        except DrawingIntakeError as exc:
            return _error(
                exc.status_code, exc.code, str(exc), session_id=session.session_id, **exc.details
            )
        except Exception as exc:  # pragma: no cover - defensive
            return _error(
                500, "PIPELINE_ERROR", f"{type(exc).__name__}: {exc}", session_id=session.session_id
            )

        session.clarification_rounds += 1
        session.updated_at = _utcnow()
        merged = dict(session.last_result)
        merged.update(outcome)
        session.last_result = merged
        session.status = str(outcome.get("status"))
        body = dict(outcome)
        body.update(
            {
                "session_id": session.session_id,
                "mode": session.mode,
                "source": session.source,
                "image": session.image,
                "image_id": session.image_id,
                "clarification_rounds": session.clarification_rounds,
                "created_at": session.created_at,
                "updated_at": session.updated_at,
                "real_vlm_connected": False,
                "live_vlm_call": False,
            }
        )
        return JSONResponse(status_code=200, content=body)

    @api.get("/sessions/{session_id}")
    def get_session(session_id: str, request: Request) -> JSONResponse:
        session = _store(request).get(session_id)
        if session is None:
            return _error(404, "SESSION_NOT_FOUND", f"drawing session {session_id!r} not found")
        body = dict(session.last_result)
        body.update(session.summary())
        return JSONResponse(status_code=200, content=body)

    return api
