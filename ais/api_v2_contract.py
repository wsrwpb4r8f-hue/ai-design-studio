"""W4（Phase 2.5）Web UI v2 上传/澄清 API 契约草案 —— 独立 FastAPI ``APIRouter`` + 工厂。

⚠️ 性质声明（必须随所有响应一起带出）
------------------------------------
* ``contract_draft_only: true`` —— 本模块**只是 API 契约草案/可执行骨架**，用于
  ``TestClient`` 离线单测与后续 Phase 2 实现对接；**没有**接入 ``ais/server.py``，
  也**没有**做浏览器 UI 渲染与真实 GPU 预览。
* ``real_vlm_connected: false`` —— **零真实 VLM/LLM/网络调用**。上传图片只做受限
  字节校验 + sha256 摘要，不落盘、不保留原图字节；``awaiting_vlm`` 状态明确表示
  真实 VLM 尚未接入。测试里传入的 ``mock_v2_spec`` 是手写 mock 数据（如
  ``docs/schema/examples/mounting_plate_from_image.v2.json``），不是 VLM 输出。
* 不伪造任何基准分数（响应中不存在 ``is_real_llm_benchmark`` 字段）。

复用的真实逻辑（非 stub）
------------------------
* ``ais.llm.prompt_lock.verify_prompt_lock`` —— 每次构造响应都实时校验当前锁定的
  ``m3-v4`` prompt/schema 哈希（``docs/schema/prompt_lock.m3_v4.json``）。
* ``ais.spec.v2_compat.validate_v2_spec`` / ``downgrade_v2_to_v1`` —— v2 校验与
  v2→v1 降级门禁（低置信度/未确认 critical 估算绝不硬生成）。
* ``ais.spec.v2_clarify.apply_clarification_reply`` —— 用户答复解析、含糊拦截、
  越界拒绝、``[用户澄清 rN]`` 留痕、完整多轮 audit。
* ``ais.spec.validate_spec`` —— 降级产出的 v1 文档用**未改动**的 v1 校验器复核。

安全边界
--------
* 仅内存 ``SessionStore``（进程退出即清空）；上传原图不落盘，校验后丢弃字节，只留
  sha256/字节数/MIME/扩展名/魔数摘要等元数据。
* 图片只接受 ``image/png`` / ``image/jpeg`` / ``image/webp``，扩展名、声明 MIME 与
  真实文件头魔数三者必须一致；SVG/XML/HTML/脚本（含伪装 ``.png``）一律 415 拒绝。
* 大小上限默认 10 MiB（``10 * 1024 * 1024`` 字节），超限 413。
* 响应绝不包含绝对服务端路径、API Key 或 prompt lock 文件路径。
* 默认仅绑 ``127.0.0.1``（由宿主服务决定；本模块不启动服务器）。

上传编码说明
------------
``POST /api/v2/sessions`` 优先接受真 ``multipart/form-data``（依赖 ``python-multipart``，
Apache-2.0）：单个文件字段 ``file``（带 filename 与 Content-Type），可选文本字段
``mock_v2_spec``（一个 JSON 对象字符串）。同时保留向后兼容的 ``application/json``
路径：``image_base64`` 为标准 RFC 4648 base64（不带 ``data:`` 前缀，不含空白），
其余字段同 multipart。两条路径走同一套校验语义（扩展名/MIME/真实魔数/10 MiB/
拒 SVG·HTML·脚本）。multipart 解析由 Starlette 完成，超过 1 MiB 的文件分段会
进入临时 ``SpooledTemporaryFile``，在 ``form.close()`` 后立即删除；本模块不保存
上传字节，只保留 sha256/字节数/MIME/扩展名/魔数摘要等元数据。

用法
----
    from ais.api_v2_contract import create_v2_contract_app
    from fastapi.testclient import TestClient
    client = TestClient(create_v2_contract_app())

或把模块级 ``router`` 挂到自己的 FastAPI app（需自行设置 ``app.state.v2_store`` 与
``app.state.v2_max_upload_bytes``）。本模块**不会**修改 ``ais/server.py``。
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from ais.llm.prompt_lock import (
    DEFAULT_LOCK_PATH,
    DEFAULT_SCHEMA_PATH,
    sha256_file,
    verify_prompt_lock,
)
from ais.spec import validate_spec
from ais.spec.schema import validator_backend
from ais.spec.v2_clarify import apply_clarification_reply
from ais.spec.v2_compat import (
    DEFAULT_CONFIDENCE_THRESHOLD,
    downgrade_v2_to_v1,
    validate_v2_spec,
)

__all__ = [
    "ALLOWED_EXTENSIONS",
    "ALLOWED_MEDIA_TYPES",
    "CONTRACT_VERSION",
    "ContractSession",
    "DEFAULT_BIND_HOST",
    "JSON_ENCODING",
    "MAX_UPLOAD_BYTES",
    "MULTIPART_ENCODING",
    "MULTIPART_FILE_FIELD",
    "MULTIPART_MOCK_SPEC_FIELD",
    "S11_MAPPING_NOTE",
    "SessionStore",
    "UPLOAD_MEDIA_TYPES",
    "UploadValidationError",
    "V2_SCHEMA_PATH",
    "build_router",
    "contract_metadata",
    "create_v2_contract_app",
    "prompt_binding",
    "router",
    "validate_image_upload",
    "validate_image_upload_bytes",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
CONTRACT_VERSION = "web-ui-v2-api-contract-draft-1"
DEFAULT_BIND_HOST = "127.0.0.1"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MiB
JSON_ENCODING = "application/json"
MULTIPART_ENCODING = "multipart/form-data"
UPLOAD_MEDIA_TYPES: tuple[str, ...] = (MULTIPART_ENCODING, JSON_ENCODING)
MULTIPART_FILE_FIELD = "file"
MULTIPART_MOCK_SPEC_FIELD = "mock_v2_spec"
ALLOWED_MEDIA_TYPES: tuple[str, ...] = ("image/png", "image/jpeg", "image/webp")
ALLOWED_EXTENSIONS: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
REJECTED_MEDIA_TYPES: tuple[str, ...] = (
    "image/svg+xml",
    "text/html",
    "application/xhtml+xml",
    "application/xml",
    "text/xml",
    "application/javascript",
    "text/javascript",
)

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_RIFF_TAG = b"RIFF"
_WEBP_TAG = b"WEBP"
_MAGIC_SIGNATURES = {
    "image/png": "89 50 4E 47 0D 0A 1A 0A (\\x89PNG\\r\\n\\x1a\\n)",
    "image/jpeg": "FF D8 FF (\\xff\\xd8\\xff)",
    "image/webp": "52 49 46 46 .... 57 45 42 50 (RIFF....WEBP)",
}
# 仅当文件头魔数不是任何允许的栅格图格式时，再用这些标记区分「SVG/HTML/脚本」。
_XSS_MARKERS: tuple[bytes, ...] = (
    b"<svg",
    b"<script",
    b"<?xml",
    b"<!doctype",
    b"<html",
    b"<iframe",
    b"<body",
    b"javascript:",
    b"onload=",
    b"onerror=",
)

S11_MAPPING_NOTE = (
    "v2→v1 映射口径说明（S11）：v1.0 语义 S11 规定 source=user 必须 confirmed=true，"
    "且 ai_default+confirmed=true 非法，v1 source 枚举也没有 image_estimate；因此降级时"
    "已确认的图生估算项被映射为 source=user/confirmed=true，未确认的次要估算项映射为"
    "source=ai_default/confirmed=false。这是 v1 S11 约束下的映射取舍，**不是**把图生估算"
    "冒充成用户实测值或用户原话——原始 source=image_estimate、confidence、evidence_ref、"
    "estimate_note 均保留在 dropped_v2_fields 与 assumptions 溯源文本中，UI 必须明确标注"
    "该数值来自图片估算且置信度/证据可追溯。"
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
V2_SCHEMA_PATH = _REPO_ROOT / "docs" / "schema" / "part_spec.v2.schema.json"
V1_SCHEMA_PATH = DEFAULT_SCHEMA_PATH

DISCLAIMER = (
    "contract draft only: this API is an offline executable contract skeleton for W4; "
    "no real VLM/LLM is connected, no browser UI rendering and no real GPU preview exist, "
    "and this router is not mounted in ais/server.py."
)


# ---------------------------------------------------------------------------
# Errors / helpers
# ---------------------------------------------------------------------------
class UploadValidationError(Exception):
    """受限上传校验失败（携带 HTTP 状态码与结构化错误码）。"""

    def __init__(self, status_code: int, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _flags() -> dict[str, bool]:
    """Every response must carry these two flags explicitly."""
    return {"contract_draft_only": True, "real_vlm_connected": False}


def _error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    binding: dict[str, Any] | None = None,
    **extra: Any,
) -> JSONResponse:
    error: dict[str, Any] = {"code": code, "message": message}
    error.update(extra)
    body: dict[str, Any] = {"error": error}
    if binding is not None:
        body["prompt_binding"] = binding
    body.update(_flags())
    return JSONResponse(status_code=status_code, content=body)


def _sanitize_mismatches(mismatches: Any) -> list[dict[str, Any]]:
    """只保留 target/reason，绝不带出 verify_prompt_lock 里的绝对 lock_path。"""
    out: list[dict[str, Any]] = []
    if not isinstance(mismatches, list):
        return out
    for item in mismatches:
        if not isinstance(item, dict):
            continue
        out.append({"target": item.get("target"), "reason": item.get("reason")})
    return out


def prompt_binding() -> dict[str, Any]:
    """实时读取当前 prompt 锁，生成契约/会话响应共用的哈希绑定摘要。

    不包含 ``verify_prompt_lock()["lock_path"]``（服务端绝对路径）。
    """
    verify = verify_prompt_lock()
    lock_doc: dict[str, Any] = {}
    try:
        loaded = json.loads(DEFAULT_LOCK_PATH.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            lock_doc = loaded
    except (OSError, ValueError):
        lock_doc = {}

    schema_sha: str | None = None
    schema_entry = lock_doc.get("schema")
    if isinstance(schema_entry, dict) and isinstance(schema_entry.get("sha256"), str):
        schema_sha = schema_entry["sha256"]
    if schema_sha is None:
        try:
            schema_sha = sha256_file(V1_SCHEMA_PATH)
        except OSError:
            schema_sha = None

    v2_schema_sha: str | None = None
    v2_schema_version: str | None = None
    try:
        v2_schema_sha = sha256_file(V2_SCHEMA_PATH)
        v2_doc = json.loads(V2_SCHEMA_PATH.read_text(encoding="utf-8"))
        props = v2_doc.get("properties") if isinstance(v2_doc, dict) else None
        ver_prop = props.get("schema_version") if isinstance(props, dict) else None
        if isinstance(ver_prop, dict) and isinstance(ver_prop.get("const"), str):
            v2_schema_version = ver_prop["const"]
    except (OSError, ValueError):
        pass

    mismatch_summary = _sanitize_mismatches(verify.get("mismatches"))
    return {
        "prompt_template_version": verify.get("prompt_version"),
        "prompt_lock_id": verify.get("lock_id"),
        "prompt_lock_ok": bool(verify.get("ok")),
        "prompt_lock_sha256": verify.get("lock_sha256"),
        "prompt_lock_checked": list(verify.get("checked") or []),
        "prompt_lock_mismatch_count": len(mismatch_summary),
        "prompt_lock_mismatches": mismatch_summary,
        "prompt_lock_normalization": lock_doc.get("normalization"),
        "hash_algorithm": lock_doc.get("hash_algorithm", "sha256"),
        "part_spec_v1_schema_sha256": schema_sha,
        "part_spec_v2_schema_version": v2_schema_version,
        "part_spec_v2_schema_sha256": v2_schema_sha,
        "not_a_benchmark_score": True,
    }


def contract_metadata() -> dict[str, Any]:
    """``GET /api/v2/contract`` 的完整契约元数据（实时绑定 W1 哈希）。"""
    binding = prompt_binding()
    endpoints = [
        {
            "method": "GET",
            "path": "/api/v2/contract",
            "summary": f"契约版本、{binding.get('prompt_template_version')} 锁校验摘要、限制值、端点清单与草案声明",
        },
        {
            "method": "POST",
            "path": "/api/v2/sessions",
            "summary": (
                "上传图像（multipart/form-data 文件字段 file，或兼容的 JSON+image_base64）做受限字节校验，"
                "可选 mock_v2_spec 供契约测试"
            ),
        },
        {
            "method": "GET",
            "path": "/api/v2/sessions/{session_id}",
            "summary": "查询会话状态、审计轨迹、当前 open_questions、能否进入降级",
        },
        {
            "method": "POST",
            "path": "/api/v2/sessions/{session_id}/clarify",
            "summary": "提交一轮澄清答复（复用 v2_clarify；含糊拦截/越界拒绝 422；写 audit 与 [用户澄清 rN]）",
        },
        {
            "method": "POST",
            "path": "/api/v2/sessions/{session_id}/downgrade",
            "summary": "v2→v1 降级（复用 v2_compat；未解决 blocking 问题 409；成功产出合法 v1 + 溯源）",
        },
        {
            "method": "DELETE",
            "path": "/api/v2/sessions/{session_id}",
            "summary": "清理内存会话",
        },
    ]
    return {
        "contract_version": CONTRACT_VERSION,
        "contract_status": "draft",
        "contract_draft_only": True,
        "real_vlm_connected": False,
        "web_ui_render_implemented": False,
        "real_gpu_preview_implemented": False,
        "mounted_in_ais_server": False,
        "not_a_benchmark_score": True,
        # 顶层平铺 prompt/schema 绑定字段（便于客户端与单测直接读取）
        **binding,
        "prompt_binding": binding,
        "limits": {
            "max_upload_bytes": MAX_UPLOAD_BYTES,
            "max_upload_mib": 10,
            "allowed_media_types": list(ALLOWED_MEDIA_TYPES),
            "allowed_extensions": sorted(ALLOWED_EXTENSIONS),
            "rejected_media_types": list(REJECTED_MEDIA_TYPES),
            "magic_signatures": dict(_MAGIC_SIGNATURES),
            "upload_encoding": (
                "multipart/form-data with one file part named 'file' (and optional text field "
                "mock_v2_spec containing a JSON object); application/json with standard base64 in "
                "image_base64 (no data: prefix) remains supported for backward compatibility"
            ),
            "upload_encodings_supported": list(UPLOAD_MEDIA_TYPES),
            "multipart_file_field": MULTIPART_FILE_FIELD,
            "multipart_mock_spec_field": MULTIPART_MOCK_SPEC_FIELD,
            "multipart_parser": "python-multipart 0.0.37 (Apache-2.0) via Starlette request.form()",
            "confidence_threshold": DEFAULT_CONFIDENCE_THRESHOLD,
            "session_storage": "in-memory SessionStore only (cleared on process exit)",
            "max_clarify_reply_chars": 2000,
        },
        "endpoints": endpoints,
        "state_machine": {
            "states": [
                "awaiting_vlm",
                "needs_clarification",
                "ready_to_downgrade",
                "downgraded",
            ],
            "transitions": [
                {
                    "on": "POST /api/v2/sessions (valid image, no mock_v2_spec)",
                    "to": "awaiting_vlm",
                    "note": "real_vlm_connected=false；仅有图像 sha256 元数据",
                },
                {
                    "on": "POST /api/v2/sessions (valid image + mock_v2_spec with blocking gate)",
                    "to": "needs_clarification",
                    "note": "open_questions/clarification_questions 非空，blocks_codegen=true",
                },
                {
                    "on": "POST /api/v2/sessions (valid image + mock_v2_spec, no blocking gate)",
                    "to": "ready_to_downgrade",
                    "note": "can_downgrade=true，调用 /downgrade 才产出 v1_spec",
                },
                {
                    "on": "POST /clarify (ambiguous_blocked or rejected)",
                    "to": "needs_clarification",
                    "note": "HTTP 422，blocks_codegen=true，v1_spec=null",
                },
                {
                    "on": "POST /clarify (confirmed, all blocking resolved)",
                    "to": "ready_to_downgrade",
                    "note": "仍须显式 POST /downgrade 才产出 v1_spec",
                },
                {
                    "on": "POST /downgrade (success)",
                    "to": "downgraded",
                    "note": "产出合法 v1_spec + dropped_v2_fields + 溯源 assumptions",
                },
                {
                    "on": "POST /clarify (confirmed, after a prior downgrade)",
                    "to": "ready_to_downgrade | needs_clarification",
                    "note": "新的成功澄清会使旧 v1_spec 失效，需重新 POST /downgrade",
                },
            ],
        },
        "error_codes": [
            {"status": 400, "code": "INVALID_FILENAME", "meaning": "文件名为空/非法/过长"},
            {"status": 400, "code": "EMPTY_FILE", "meaning": "上传字节为空"},
            {"status": 400, "code": "INVALID_BASE64", "meaning": "image_base64 不是合法标准 base64（或带了 data: 前缀）"},
            {"status": 400, "code": "INVALID_MULTIPART", "meaning": "multipart/form-data 请求体畸形（缺 boundary、分段头非法等）"},
            {"status": 404, "code": "SESSION_NOT_FOUND", "meaning": "session_id 不存在（内存会话已删除或从未创建）"},
            {"status": 404, "code": "TARGET_NOT_FOUND", "meaning": "clarify 的 target_id 不在当前 v2 spec 中"},
            {"status": 409, "code": "AWAITING_VLM", "meaning": "会话处于 awaiting_vlm（无 v2 spec），clarify/downgrade 被拒"},
            {"status": 409, "code": "CLARIFICATION_REQUIRED", "meaning": "downgrade 被未解决 blocking 澄清项拦截（blocks_codegen=true, v1_spec=null）"},
            {"status": 413, "code": "FILE_TOO_LARGE", "meaning": "图片超过 10 MiB 上限"},
            {"status": 415, "code": "UNSUPPORTED_EXTENSION", "meaning": "扩展名不在 .png/.jpg/.jpeg/.webp 内（如 .svg/.html/.txt）"},
            {"status": 415, "code": "UNSUPPORTED_MEDIA_TYPE", "meaning": "声明 MIME 不在 image/png、image/jpeg、image/webp 内（含 image/svg+xml、text/html 等）"},
            {"status": 415, "code": "MIME_EXTENSION_MISMATCH", "meaning": "声明 MIME 与扩展名不一致"},
            {"status": 415, "code": "MAGIC_MISMATCH", "meaning": "真实文件头魔数与声明的栅格图类型不一致或不是允许的图片格式"},
            {"status": 415, "code": "XSS_CONTENT_REJECTED", "meaning": "SVG/XML/HTML/脚本内容（含伪装成 .png 的载荷）被拒"},
            {"status": 415, "code": "UNSUPPORTED_REQUEST_CONTENT_TYPE", "meaning": "请求 Content-Type 既不是 multipart/form-data 也不是 application/json"},
            {"status": 422, "code": "INVALID_V2_SPEC", "meaning": "POST /sessions 传入的 mock_v2_spec 未通过 v2 结构/语义校验（multipart 下须为 JSON 对象字符串）"},
            {"status": 422, "code": "AMBIGUOUS_BLOCKED", "meaning": "clarify 答复含糊（outcome=ambiguous_blocked），保持未确认并阻塞"},
            {"status": 422, "code": "CLARIFICATION_REJECTED", "meaning": "clarify 答复数值越界/非法（outcome=rejected），不写回并阻塞"},
            {"status": 422, "code": "INVALID_REQUEST", "meaning": "请求体字段校验失败（缺 file 字段/多个 file 字段/JSON 字段缺失或类型错）"},
        ],
        "security": {
            "default_bind_host": DEFAULT_BIND_HOST,
            "in_memory_store_only": True,
            "user_uploads_written_to_disk": False,
            "raw_image_bytes_retained": False,
            "multipart_parser_transient_spool": (
                "Starlette spools file parts larger than 1 MiB to a transient SpooledTemporaryFile "
                "during request parsing; it is closed (deleted) right after validation and "
                "never kept by this app"
            ),
            "upload_metadata_kept": ["filename (basename only)", "content_type", "extension", "size_bytes", "sha256", "magic_verified"],
            "svg_html_script_rejected": True,
            "mime_extension_magic_must_agree": True,
            "absolute_server_path_leak": "prevented (prompt lock path / repo paths are never returned)",
            "secret_leak": "prevented (no API keys or env values are read or returned)",
            "mounted_in_ais_server": False,
        },
        "disclaimers": [
            "contract_draft_only=true",
            "real_vlm_connected=false (zero real VLM/LLM/network calls)",
            "未做浏览器 UI 渲染与真实 GPU 预览",
            "未挂载进 ais/server.py，不改变任何既有运行时",
            "mock_v2_spec 是契约测试用的手写 mock 数据，不是真实 VLM 输出",
        ],
        "disclaimer": DISCLAIMER,
    }


# ---------------------------------------------------------------------------
# Upload validation (filename / MIME / extension / magic / size)
# ---------------------------------------------------------------------------
def _sanitize_filename(filename: Any) -> str:
    if not isinstance(filename, str):
        raise UploadValidationError(400, "INVALID_FILENAME", "filename must be a string")
    # 只保留 basename，剥离 *nix / Windows 路径（防路径穿越，且绝不回显服务端路径）
    name = filename.replace("\\", "/").split("/")[-1].strip()
    if not name or name in (".", ".."):
        raise UploadValidationError(400, "INVALID_FILENAME", "filename must not be empty")
    if "\x00" in name:
        raise UploadValidationError(400, "INVALID_FILENAME", "filename contains NUL byte")
    if len(name) > 200:
        raise UploadValidationError(400, "INVALID_FILENAME", "filename too long (max 200 chars)")
    return name


def _normalize_content_type(content_type: Any) -> str:
    if not isinstance(content_type, str):
        raise UploadValidationError(415, "UNSUPPORTED_MEDIA_TYPE", "content_type must be a string")
    return content_type.split(";")[0].strip().lower()


def _validate_name_and_type(filename: Any, content_type: Any) -> tuple[str, str, str, str]:
    """Return (basename, extension, normalized_mime, extension_mime)."""
    name = _sanitize_filename(filename)
    dot = name.rfind(".")
    ext = name[dot:].lower() if dot > 0 else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise UploadValidationError(
            415,
            "UNSUPPORTED_EXTENSION",
            f"extension {ext or '(none)'!r} is not allowed; allowed: .png, .jpg, .jpeg, .webp",
            extension=ext,
        )
    declared = _normalize_content_type(content_type)
    if declared in REJECTED_MEDIA_TYPES:
        raise UploadValidationError(
            415,
            "UNSUPPORTED_MEDIA_TYPE",
            f"media type {declared!r} is explicitly rejected (SVG/XML/HTML/script not allowed)",
            declared_content_type=declared,
        )
    if declared not in ALLOWED_MEDIA_TYPES:
        raise UploadValidationError(
            415,
            "UNSUPPORTED_MEDIA_TYPE",
            f"media type {declared!r} is not allowed; allowed: image/png, image/jpeg, image/webp",
            declared_content_type=declared,
        )
    ext_mime = ALLOWED_EXTENSIONS[ext]
    if declared != ext_mime:
        raise UploadValidationError(
            415,
            "MIME_EXTENSION_MISMATCH",
            f"declared content_type {declared!r} does not match extension {ext!r} (expected {ext_mime!r})",
            declared_content_type=declared,
            extension=ext,
            expected_content_type=ext_mime,
        )
    return name, ext, declared, ext_mime


def _decode_image_base64(image_base64: Any, max_upload_bytes: int) -> bytes:
    if not isinstance(image_base64, str):
        raise UploadValidationError(400, "INVALID_BASE64", "image_base64 must be a string")
    s = image_base64.strip()
    if s.lower().startswith("data:"):
        raise UploadValidationError(
            400,
            "INVALID_BASE64",
            "data URL prefix is not accepted; send raw standard base64 in image_base64",
        )
    if not s:
        return b""
    # base64 文本长度预检，避免超限请求被整段解码
    max_b64_chars = ((max_upload_bytes + 2) // 3) * 4 + 4
    if len(s) > max_b64_chars:
        raise UploadValidationError(
            413,
            "FILE_TOO_LARGE",
            f"base64 payload is too large; max upload is {max_upload_bytes} bytes",
            max_upload_bytes=max_upload_bytes,
            base64_chars=len(s),
        )
    if any(ch.isspace() for ch in s):
        raise UploadValidationError(
            400, "INVALID_BASE64", "image_base64 must not contain whitespace or newlines"
        )
    try:
        raw = base64.b64decode(s, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise UploadValidationError(400, "INVALID_BASE64", f"image_base64 is not valid standard base64: {exc}") from None
    return raw


def _sniff_magic(raw: bytes) -> str | None:
    if raw.startswith(_PNG_MAGIC):
        return "image/png"
    if raw.startswith(_JPEG_MAGIC):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == _RIFF_TAG and raw[8:12] == _WEBP_TAG:
        return "image/webp"
    return None


def _finalize_image_validation(
    name: str,
    ext: str,
    declared: str,
    raw: bytes,
    max_upload_bytes: int,
) -> dict[str, Any]:
    """**原始字节**上的剩余校验（大小 / 空文件 / 真实魔数 / XSS），返回元数据摘要。"""
    if len(raw) > max_upload_bytes:
        raise UploadValidationError(
            413,
            "FILE_TOO_LARGE",
            f"uploaded image is {len(raw)} bytes; max upload is {max_upload_bytes} bytes",
            max_upload_bytes=max_upload_bytes,
            received_bytes=len(raw),
        )
    if len(raw) == 0:
        raise UploadValidationError(400, "EMPTY_FILE", "uploaded image is empty (0 bytes)")

    magic = _sniff_magic(raw)
    if magic is None:
        sniff = raw[:1024].lower()
        if any(marker in sniff for marker in _XSS_MARKERS):
            raise UploadValidationError(
                415,
                "XSS_CONTENT_REJECTED",
                "SVG/XML/HTML/script content is rejected (magic number is not PNG/JPEG/WebP)",
                declared_content_type=declared,
            )
        raise UploadValidationError(
            415,
            "MAGIC_MISMATCH",
            "file header does not match any allowed raster image signature (PNG/JPEG/WebP); "
            "SVG/HTML/script and other formats are rejected",
            declared_content_type=declared,
        )
    if magic != declared:
        raise UploadValidationError(
            415,
            "MAGIC_MISMATCH",
            f"declared content_type {declared!r} does not match detected file magic {magic!r}",
            declared_content_type=declared,
            detected_content_type=magic,
        )

    return {
        "filename": name,
        "extension": ext,
        "content_type": declared,
        "size_bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "magic_verified": True,
        "magic_signature": magic,
        "stored_on_disk": False,
        "raw_bytes_retained": False,
    }


def validate_image_upload(
    filename: Any,
    content_type: Any,
    image_base64: Any,
    *,
    max_upload_bytes: int = MAX_UPLOAD_BYTES,
) -> dict[str, Any]:
    """校验 JSON+base64 上传图像（扩展名 + MIME + 真实魔数 + 大小），返回仅元数据摘要（不保留字节）。"""
    name, ext, declared, _ext_mime = _validate_name_and_type(filename, content_type)
    raw = _decode_image_base64(image_base64, max_upload_bytes)
    return _finalize_image_validation(name, ext, declared, raw, max_upload_bytes)


def validate_image_upload_bytes(
    filename: Any,
    content_type: Any,
    raw: bytes,
    *,
    max_upload_bytes: int = MAX_UPLOAD_BYTES,
) -> dict[str, Any]:
    """同 ``validate_image_upload``，但直接收原始字节（用于真 ``multipart/form-data`` 上传）。"""
    name, ext, declared, _ext_mime = _validate_name_and_type(filename, content_type)
    return _finalize_image_validation(name, ext, declared, bytes(raw), max_upload_bytes)


# ---------------------------------------------------------------------------
# In-memory session store
# ---------------------------------------------------------------------------
@dataclass
class ContractSession:
    session_id: str
    created_at: str
    updated_at: str
    status: str  # awaiting_vlm | needs_clarification | ready_to_downgrade | downgraded
    image: dict[str, Any]
    v2_spec: dict[str, Any] | None = None
    v2_spec_source: str = "none"  # none | client_mock
    evidence_history: list[dict[str, Any]] = field(default_factory=list)
    audit_log: list[dict[str, Any]] = field(default_factory=list)
    rounds: int = 0
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD
    v1_spec: dict[str, Any] | None = None
    dropped_v2_fields: list[dict[str, Any]] = field(default_factory=list)
    prompt_binding: dict[str, Any] = field(default_factory=dict)


class SessionStore:
    """线程安全的内存会话存储；不落盘，进程退出即清空。"""

    def __init__(self) -> None:
        self._sessions: dict[str, ContractSession] = {}
        self._lock = threading.Lock()

    def add(self, session: ContractSession) -> None:
        with self._lock:
            self._sessions[session.session_id] = session

    def get(self, session_id: str) -> ContractSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def delete(self, session_id: str) -> bool:
        with self._lock:
            return self._sessions.pop(session_id, None) is not None

    def list_ids(self) -> list[str]:
        with self._lock:
            return list(self._sessions)

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------
class SessionCreateIn(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=1, max_length=100)
    image_base64: str = Field(description="standard RFC 4648 base64 of the raw image bytes (no data: prefix)")
    mock_v2_spec: dict[str, Any] | None = Field(
        default=None,
        description="optional mock PartSpec v2.0 for contract tests (never a real VLM output)",
    )


class ClarifyIn(BaseModel):
    target_kind: Literal["parameter", "constraint"] = "parameter"
    target_id: str = Field(min_length=1, max_length=64)
    reply: str = Field(default="", max_length=2000)


# ---------------------------------------------------------------------------
# Session view helpers
# ---------------------------------------------------------------------------
def _open_questions(spec: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(spec, dict):
        return []
    return [
        copy.deepcopy(q)
        for q in (spec.get("open_questions") or [])
        if isinstance(q, dict) and q.get("status") == "open"
    ]


def _clarification_assumptions(spec: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(spec, dict):
        return []
    out: list[dict[str, Any]] = []
    for a in spec.get("assumptions") or []:
        if isinstance(a, dict) and isinstance(a.get("text"), str) and a["text"].startswith("[用户澄清 r"):
            out.append({"id": a.get("id"), "text": a["text"]})
    return out


def _gate_state(spec: dict[str, Any] | None, threshold: float) -> dict[str, Any]:
    """用真实 v2_compat 计算当前门禁/降级状态（纯函数，无副作用）。"""
    if spec is None:
        return {
            "can_downgrade": False,
            "blocks_codegen": True,
            "downgrade_status": "awaiting_vlm",
            "clarification_questions": [],
            "warnings": [],
            "gate_issues": [],
            "errors": [],
        }
    val = validate_v2_spec(spec, confidence_threshold=threshold)
    dr = downgrade_v2_to_v1(spec, confidence_threshold=threshold)
    clar = [q.to_dict() for q in (dr.clarification_questions or val.clarification_questions)]
    return {
        "can_downgrade": bool(dr.ok),
        "blocks_codegen": bool(dr.blocks_codegen),
        "downgrade_status": dr.status,
        "clarification_questions": clar,
        "warnings": list(dr.warnings) if dr.warnings else list(val.warnings),
        "gate_issues": list(val.gate_issues),
        "errors": list(val.errors) if val.errors else list(dr.errors),
    }


def _session_view(session: ContractSession, binding: dict[str, Any]) -> dict[str, Any]:
    gate = _gate_state(session.v2_spec, session.confidence_threshold)
    evidence_unchanged = session.v2_spec is None or (
        session.v2_spec.get("evidence") == session.evidence_history
    )
    return {
        "session_id": session.session_id,
        "status": session.status,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
        "image": copy.deepcopy(session.image),
        "awaiting_vlm": session.status == "awaiting_vlm",
        "v2_spec_present": session.v2_spec is not None,
        "v2_spec_source": session.v2_spec_source,
        "v2_spec": session.v2_spec,
        "open_questions": _open_questions(session.v2_spec),
        "clarification_questions": gate["clarification_questions"],
        "audit_log": copy.deepcopy(session.audit_log),
        "rounds": session.rounds,
        "can_downgrade": gate["can_downgrade"] if session.v1_spec is None else False,
        "blocks_codegen": gate["blocks_codegen"] if session.v1_spec is None else False,
        "downgrade_status": "downgraded" if session.status == "downgraded" else gate["downgrade_status"],
        "clarification_assumptions": _clarification_assumptions(session.v2_spec),
        "evidence_history": copy.deepcopy(session.evidence_history),
        "evidence_unchanged": evidence_unchanged,
        "warnings": gate["warnings"],
        "gate_issues": gate["gate_issues"],
        "errors": gate["errors"],
        "v1_spec": copy.deepcopy(session.v1_spec) if session.status == "downgraded" else None,
        "dropped_v2_fields_count": len(session.dropped_v2_fields),
        "prompt_binding": binding,
        "disclaimer": DISCLAIMER,
        **_flags(),
    }


def _store(request: Request) -> SessionStore:
    store = getattr(request.app.state, "v2_store", None)
    if store is None:  # pragma: no cover - defensive if router mounted without state
        store = SessionStore()
        request.app.state.v2_store = store
    return store


def _max_upload_bytes(request: Request) -> int:
    value = getattr(request.app.state, "v2_max_upload_bytes", MAX_UPLOAD_BYTES)
    return int(value)


def _not_found(session_id: str, binding: dict[str, Any]) -> JSONResponse:
    return _error_response(
        404,
        "SESSION_NOT_FOUND",
        f"session {session_id!r} not found (in-memory session store)",
        binding=binding,
        session_id=session_id,
    )


# ---------------------------------------------------------------------------
# Request parsing (real multipart/form-data + backward-compatible JSON+base64)
# ---------------------------------------------------------------------------
def _request_media_type(request: Request) -> str:
    raw = request.headers.get("content-type", "")
    return raw.split(";", 1)[0].strip().lower()


def _validation_issues(exc: ValidationError, prefix: tuple[str, ...] = ("body",)) -> list[dict[str, Any]]:
    return [
        {
            "loc": [*prefix, *list(err.get("loc", []))],
            "msg": err.get("msg"),
            "type": err.get("type"),
        }
        for err in exc.errors()
    ]


async def _parse_json_session_request(request: Request) -> SessionCreateIn:
    """向后兼容路径：``application/json`` + ``image_base64``。"""
    body = await request.body()
    try:
        data = json.loads(body)
    except (UnicodeDecodeError, ValueError):
        raise UploadValidationError(
            422,
            "INVALID_REQUEST",
            "request validation failed",
            issues=[
                {
                    "loc": ["body"],
                    "msg": "request body is not valid JSON",
                    "type": "json_invalid",
                }
            ],
        ) from None
    try:
        return SessionCreateIn.model_validate(data)
    except ValidationError as exc:
        raise UploadValidationError(
            422,
            "INVALID_REQUEST",
            "request validation failed",
            issues=_validation_issues(exc),
        ) from None


async def _parse_multipart_session_request(
    request: Request, max_upload_bytes: int
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """解析真 ``multipart/form-data``：单个文件字段 ``file`` + 可选 JSON 文本字段 ``mock_v2_spec``。

    返回 ``(image_meta, mock_v2_spec)``。文件字节只用于校验与 sha256，返回前已从
    UploadFile 读出并在 ``form.close()`` 后释放（不落盘保留）。
    """
    try:
        form = await request.form(max_files=8, max_fields=16)
    except StarletteHTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else "malformed multipart/form-data request"
        raise UploadValidationError(
            400, "INVALID_MULTIPART", f"malformed multipart/form-data request: {detail}"
        ) from None
    except MultiPartException as exc:
        raise UploadValidationError(
            400, "INVALID_MULTIPART", f"malformed multipart/form-data request: {exc.message}"
        ) from None

    try:
        file_parts: list[tuple[str, UploadFile]] = []
        text_fields: dict[str, str] = {}
        for key, value in form.multi_items():
            if isinstance(value, UploadFile):
                file_parts.append((key, value))
            else:
                text_fields[key] = value

        wrong_file_fields = sorted({k for k, _ in file_parts if k != MULTIPART_FILE_FIELD})
        target_parts = [v for k, v in file_parts if k == MULTIPART_FILE_FIELD]
        if wrong_file_fields:
            raise UploadValidationError(
                422,
                "INVALID_REQUEST",
                "request validation failed",
                issues=[
                    {
                        "loc": ["body", wrong_file_fields[0]],
                        "msg": f"file parts are only accepted under field {MULTIPART_FILE_FIELD!r}",
                        "type": "value_error",
                    }
                ],
            )
        if not target_parts:
            raise UploadValidationError(
                422,
                "INVALID_REQUEST",
                "request validation failed",
                issues=[
                    {
                        "loc": ["body", MULTIPART_FILE_FIELD],
                        "msg": "multipart/form-data must include one file part named 'file'",
                        "type": "missing",
                    }
                ],
            )
        if len(target_parts) > 1:
            raise UploadValidationError(
                422,
                "INVALID_REQUEST",
                "request validation failed",
                issues=[
                    {
                        "loc": ["body", MULTIPART_FILE_FIELD],
                        "msg": "exactly one file part named 'file' is allowed",
                        "type": "value_error",
                    }
                ],
            )
        upload = target_parts[0]

        mock_spec: dict[str, Any] | None = None
        if MULTIPART_MOCK_SPEC_FIELD in text_fields:
            raw_spec = text_fields[MULTIPART_MOCK_SPEC_FIELD]
            try:
                parsed = json.loads(raw_spec)
            except (TypeError, ValueError) as exc:
                raise UploadValidationError(
                    422,
                    "INVALID_V2_SPEC",
                    "mock_v2_spec field must be a JSON-encoded object",
                    errors=[f"mock_v2_spec is not valid JSON: {exc}"],
                    warnings=[],
                    gate_issues=[],
                    blocks_codegen=True,
                ) from None
            if not isinstance(parsed, dict):
                raise UploadValidationError(
                    422,
                    "INVALID_V2_SPEC",
                    "mock_v2_spec field must be a JSON-encoded object",
                    errors=["mock_v2_spec must be a JSON object"],
                    warnings=[],
                    gate_issues=[],
                    blocks_codegen=True,
                )
            mock_spec = parsed

        # 先校验文件名/扩展名/声明 MIME（不读字节就能拒的尽早拒）
        name, ext, declared, _ext_mime = _validate_name_and_type(upload.filename, upload.content_type)

        size_hint = getattr(upload, "size", None)
        if isinstance(size_hint, int) and size_hint > max_upload_bytes:
            raise UploadValidationError(
                413,
                "FILE_TOO_LARGE",
                f"uploaded image is {size_hint} bytes; max upload is {max_upload_bytes} bytes",
                max_upload_bytes=max_upload_bytes,
                received_bytes=size_hint,
            )
        # 最多读 max+1 字节，避免超限请求把内存赌满
        raw = await upload.read(max_upload_bytes + 1)
        image_meta = _finalize_image_validation(name, ext, declared, raw, max_upload_bytes)
        return image_meta, mock_spec
    finally:
        await form.close()


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------
def build_router() -> APIRouter:
    api = APIRouter(prefix="/api/v2", tags=["v2-contract-draft"])

    # ------------------------------------------------------------------ contract
    @api.get("/contract")
    def get_contract() -> JSONResponse:
        return JSONResponse(status_code=200, content=contract_metadata())

    # ------------------------------------------------------------------ sessions
    @api.post("/sessions", status_code=201)
    async def create_session(request: Request) -> JSONResponse:
        binding = prompt_binding()
        max_upload_bytes = _max_upload_bytes(request)
        media_type = _request_media_type(request)
        mock_v2_spec: dict[str, Any] | None = None
        try:
            if media_type == MULTIPART_ENCODING:
                image_meta, mock_v2_spec = await _parse_multipart_session_request(
                    request, max_upload_bytes
                )
            elif media_type == JSON_ENCODING:
                payload = await _parse_json_session_request(request)
                image_meta = validate_image_upload(
                    payload.filename,
                    payload.content_type,
                    payload.image_base64,
                    max_upload_bytes=max_upload_bytes,
                )
                mock_v2_spec = payload.mock_v2_spec
            else:
                raise UploadValidationError(
                    415,
                    "UNSUPPORTED_REQUEST_CONTENT_TYPE",
                    "request Content-Type must be multipart/form-data (preferred) or application/json",
                    received_content_type=media_type or None,
                    allowed_request_content_types=list(UPLOAD_MEDIA_TYPES),
                )
        except UploadValidationError as exc:
            return _error_response(exc.status_code, exc.code, exc.message, binding=binding, **exc.details)

        threshold = DEFAULT_CONFIDENCE_THRESHOLD
        v2_spec: dict[str, Any] | None = None
        source = "none"
        status = "awaiting_vlm"
        clar_qs: list[dict[str, Any]] = []
        warnings: list[str] = []
        gate_issues: list[str] = []
        evidence_history: list[dict[str, Any]] = []

        if mock_v2_spec is not None:
            spec = copy.deepcopy(mock_v2_spec)
            val = validate_v2_spec(spec, confidence_threshold=threshold)
            if val.errors:
                return _error_response(
                    422,
                    "INVALID_V2_SPEC",
                    "mock_v2_spec failed v2 structural/semantic validation",
                    binding=binding,
                    errors=list(val.errors),
                    warnings=list(val.warnings),
                    gate_issues=list(val.gate_issues),
                    blocks_codegen=True,
                )
            v2_spec = spec
            source = "client_mock"
            evidence_history = copy.deepcopy(spec.get("evidence") or [])
            warnings = list(val.warnings)
            gate_issues = list(val.gate_issues)
            clar_qs = [q.to_dict() for q in val.clarification_questions]
            status = "needs_clarification" if (val.needs_clarification or val.blocks_codegen) else "ready_to_downgrade"

        store = _store(request)
        now = _utcnow()
        session = ContractSession(
            session_id=uuid.uuid4().hex,
            created_at=now,
            updated_at=now,
            status=status,
            image=image_meta,
            v2_spec=v2_spec,
            v2_spec_source=source,
            evidence_history=evidence_history,
            confidence_threshold=threshold,
            prompt_binding=copy.deepcopy(binding),
        )
        store.add(session)

        if status == "awaiting_vlm":
            message = (
                "image validated (metadata/sha256 only, bytes discarded); real VLM is NOT connected: "
                "session is awaiting_vlm. Pass mock_v2_spec for contract tests only."
            )
        elif status == "needs_clarification":
            message = (
                "mock v2 spec has blocking clarification items; call POST /clarify for each open question "
                "before POST /downgrade."
            )
        else:
            message = (
                "mock v2 spec passed v2 validation with no blocking clarification; "
                "call POST /downgrade to produce a v1 spec."
            )

        body = {
            "session_id": session.session_id,
            "status": status,
            "created_at": now,
            "updated_at": now,
            "image": image_meta,
            "awaiting_vlm": status == "awaiting_vlm",
            "v2_spec_present": v2_spec is not None,
            "v2_spec_source": source,
            "open_questions": _open_questions(v2_spec),
            "clarification_questions": clar_qs,
            "rounds": 0,
            "audit_log": [],
            "can_downgrade": status == "ready_to_downgrade",
            "blocks_codegen": status != "ready_to_downgrade",
            "warnings": warnings,
            "gate_issues": gate_issues,
            "message": message,
            "prompt_binding": binding,
            "disclaimer": DISCLAIMER,
            **_flags(),
        }
        return JSONResponse(status_code=201, content=body)

    @api.get("/sessions/{session_id}")
    def get_session(session_id: str, request: Request) -> JSONResponse:
        binding = prompt_binding()
        session = _store(request).get(session_id)
        if session is None:
            return _not_found(session_id, binding)
        return JSONResponse(status_code=200, content=_session_view(session, binding))

    @api.post("/sessions/{session_id}/clarify")
    def clarify_session(session_id: str, payload: ClarifyIn, request: Request) -> JSONResponse:
        binding = prompt_binding()
        session = _store(request).get(session_id)
        if session is None:
            return _not_found(session_id, binding)
        if session.v2_spec is None:
            body = {
                "session_id": session_id,
                "status": "awaiting_vlm",
                "outcome": "awaiting_vlm",
                "accepted": False,
                "blocks_codegen": True,
                "v1_spec": None,
                "error": {
                    "code": "AWAITING_VLM",
                    "message": "no v2 spec in session (real_vlm_connected=false); awaiting_vlm",
                },
                "reason": "no v2 spec in session (real_vlm_connected=false); awaiting_vlm",
                "open_questions": [],
                "clarification_questions": [],
                "rounds": session.rounds,
                "audit_log": copy.deepcopy(session.audit_log),
                "prompt_binding": binding,
                **_flags(),
            }
            return JSONResponse(status_code=409, content=body)

        spec = session.v2_spec
        if payload.target_kind == "parameter":
            exists = any(
                isinstance(p, dict) and p.get("name") == payload.target_id
                for p in (spec.get("parameters") or [])
            )
        else:
            exists = any(
                isinstance(c, dict) and c.get("id") == payload.target_id
                for c in (spec.get("constraints") or [])
            )
        if not exists:
            return _error_response(
                404,
                "TARGET_NOT_FOUND",
                f"{payload.target_kind} {payload.target_id!r} not found in current v2 spec",
                binding=binding,
                target_kind=payload.target_kind,
                target_id=payload.target_id,
            )

        round_num = session.rounds + 1
        try:
            res = apply_clarification_reply(
                spec,
                payload.target_id,
                payload.reply,
                target_kind=payload.target_kind,
                round_num=round_num,
                confidence_threshold=session.confidence_threshold,
            )
        except ValueError as exc:
            return _error_response(
                404,
                "TARGET_NOT_FOUND",
                str(exc),
                binding=binding,
                target_kind=payload.target_kind,
                target_id=payload.target_id,
            )

        entry = res.audit_log[-1].to_dict()
        dr = res.downgrade_result
        # Explicitly do NOT mutate evidence_history; v2_clarify deep-copies the spec.
        session.v2_spec = res.v2_spec
        session.rounds = round_num
        session.audit_log.append(entry)
        session.updated_at = _utcnow()
        # Any new clarification round invalidates a previously emitted v1 artifact.
        session.v1_spec = None
        session.dropped_v2_fields = []
        session.status = "ready_to_downgrade" if dr.ok else "needs_clarification"

        if dr.clarification_questions:
            clar_qs = [q.to_dict() for q in dr.clarification_questions]
        elif not dr.ok:
            clar_qs = [q.to_dict() for q in validate_v2_spec(session.v2_spec, confidence_threshold=session.confidence_threshold).clarification_questions]
        else:
            clar_qs = []

        evidence_unchanged = session.v2_spec.get("evidence") == session.evidence_history
        body = {
            "session_id": session_id,
            "outcome": entry["outcome"],
            "accepted": entry["outcome"] == "confirmed",
            "reason": entry["reason"],
            "round": round_num,
            "rounds": round_num,
            "v2_spec": res.v2_spec,
            "audit_entry": entry,
            "audit_log": copy.deepcopy(session.audit_log),
            "status": session.status,
            "downgrade_status": dr.status,
            "blocks_codegen": bool(dr.blocks_codegen),
            "can_downgrade": bool(dr.ok),
            "v1_spec": None,
            "open_questions": _open_questions(session.v2_spec),
            "clarification_questions": clar_qs,
            "clarification_assumptions": _clarification_assumptions(session.v2_spec),
            "evidence_history": copy.deepcopy(session.evidence_history),
            "evidence_unchanged": evidence_unchanged,
            "warnings": list(dr.warnings),
            "errors": list(dr.errors),
            "prompt_binding": binding,
            "disclaimer": DISCLAIMER,
            **_flags(),
        }
        if entry["outcome"] != "confirmed":
            body["error"] = {
                "code": "AMBIGUOUS_BLOCKED" if entry["outcome"] == "ambiguous_blocked" else "CLARIFICATION_REJECTED",
                "message": entry["reason"],
            }
        http_status = 200 if entry["outcome"] == "confirmed" else 422
        return JSONResponse(status_code=http_status, content=body)

    @api.post("/sessions/{session_id}/downgrade")
    def downgrade_session(session_id: str, request: Request) -> JSONResponse:
        binding = prompt_binding()
        session = _store(request).get(session_id)
        if session is None:
            return _not_found(session_id, binding)
        if session.v2_spec is None:
            body = {
                "session_id": session_id,
                "status": "awaiting_vlm",
                "downgrade_status": "awaiting_vlm",
                "blocks_codegen": True,
                "v1_spec": None,
                "error": {
                    "code": "AWAITING_VLM",
                    "message": "no v2 spec in session (real_vlm_connected=false); awaiting_vlm",
                },
                "reason": "no v2 spec in session (real_vlm_connected=false); awaiting_vlm",
                "open_questions": [],
                "clarification_questions": [],
                "warnings": [],
                "errors": [],
                "rounds": session.rounds,
                "audit_log": copy.deepcopy(session.audit_log),
                "prompt_binding": binding,
                **_flags(),
            }
            return JSONResponse(status_code=409, content=body)

        dr = downgrade_v2_to_v1(session.v2_spec, confidence_threshold=session.confidence_threshold)
        if not dr.ok:
            if dr.status == "needs_clarification":
                session.status = "needs_clarification"
            session.updated_at = _utcnow()
            clar_qs = [q.to_dict() for q in dr.clarification_questions]
            if not clar_qs:
                clar_qs = [
                    q.to_dict()
                    for q in validate_v2_spec(
                        session.v2_spec, confidence_threshold=session.confidence_threshold
                    ).clarification_questions
                ]
            cap_code = "CLARIFICATION_REQUIRED" if dr.status == "needs_clarification" else "INVALID_V2_SPEC"
            body = {
                "session_id": session_id,
                "status": dr.status,
                "downgrade_status": dr.status,
                "blocks_codegen": True,
                "v1_spec": None,
                "error": {
                    "code": cap_code,
                    "message": (
                        "blocking clarification items are still unresolved; POST /clarify first"
                        if dr.status == "needs_clarification"
                        else "v2 spec is invalid and cannot be downgraded"
                    ),
                },
                "capability_error_code": cap_code,
                "dropped_v2_fields": list(dr.dropped_v2_fields),
                "open_questions": _open_questions(session.v2_spec),
                "clarification_questions": clar_qs,
                "warnings": list(dr.warnings),
                "errors": list(dr.errors),
                "rounds": session.rounds,
                "audit_log": copy.deepcopy(session.audit_log),
                "prompt_binding": binding,
                "disclaimer": DISCLAIMER,
                **_flags(),
            }
            return JSONResponse(status_code=409, content=body)

        session.v1_spec = dr.v1_spec
        session.dropped_v2_fields = list(dr.dropped_v2_fields)
        session.status = "downgraded"
        session.updated_at = _utcnow()

        # Re-validate the downgraded document with the UNTOUCHED v1 validator.
        structural, sem = validate_spec(dr.v1_spec)
        v1_validation = {
            "schema_validator": validator_backend(),
            "structural_errors": list(structural),
            "semantic_errors": [f"[{e.code}] {e.path}: {e.message}" for e in sem.errors],
            "blocks_codegen": bool(structural) or bool(sem.blocks_codegen),
            "ok": (not structural) and bool(sem.ok),
        }

        provenance = [
            copy.deepcopy(a)
            for a in (dr.v1_spec.get("assumptions") or [])
            if isinstance(a, dict)
            and isinstance(a.get("text"), str)
            and ("图生估算溯源" in a["text"] or a["text"].startswith("[用户澄清 r"))
        ]
        has_image_estimate = any(
            isinstance(item, dict) and item.get("source") == "image_estimate"
            for pool in (session.v2_spec.get("parameters") or [], session.v2_spec.get("constraints") or [])
            for item in pool
        )
        evidence_unchanged = session.v2_spec.get("evidence") == session.evidence_history

        body = {
            "session_id": session_id,
            "status": "downgraded",
            "downgrade_status": dr.status,
            "blocks_codegen": False,
            "v1_spec": dr.v1_spec,
            "dropped_v2_fields": list(dr.dropped_v2_fields),
            "dropped_v2_field_count": len(dr.dropped_v2_fields),
            "image_estimate_provenance": provenance,
            "image_estimate_provenance_preserved": (not has_image_estimate) or bool(provenance),
            "s11_mapping_note": S11_MAPPING_NOTE,
            "v1_validation": v1_validation,
            "warnings": list(dr.warnings),
            "errors": [],
            "rounds": session.rounds,
            "audit_log": copy.deepcopy(session.audit_log),
            "open_questions": _open_questions(session.v2_spec),
            "clarification_questions": [],
            "evidence_history": copy.deepcopy(session.evidence_history),
            "evidence_unchanged": evidence_unchanged,
            "prompt_binding": binding,
            "disclaimer": DISCLAIMER,
            **_flags(),
        }
        return JSONResponse(status_code=200, content=body)

    @api.delete("/sessions/{session_id}")
    def delete_session(session_id: str, request: Request) -> JSONResponse:
        binding = prompt_binding()
        deleted = _store(request).delete(session_id)
        if not deleted:
            return _not_found(session_id, binding)
        body = {
            "session_id": session_id,
            "deleted": True,
            "prompt_binding": binding,
            **_flags(),
        }
        return JSONResponse(status_code=200, content=body)

    return api


# Independent module-level APIRouter (not mounted in ais/server.py).
router = build_router()


def create_v2_contract_app(
    *,
    store: SessionStore | None = None,
    max_upload_bytes: int | None = None,
) -> FastAPI:
    """Build a standalone FastAPI app exposing only the W4 v2 contract-draft router."""
    app = FastAPI(
        title="AI Design Studio — Web UI v2 API contract DRAFT (W4)",
        version=f"0.1.0-{CONTRACT_VERSION}",
        description=DISCLAIMER,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.v2_store = store if store is not None else SessionStore()
    app.state.v2_max_upload_bytes = int(max_upload_bytes) if max_upload_bytes is not None else MAX_UPLOAD_BYTES
    app.include_router(router)

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        issues = [
            {"loc": list(err.get("loc", [])), "msg": err.get("msg"), "type": err.get("type")}
            for err in exc.errors()
        ]
        return _error_response(
            422,
            "INVALID_REQUEST",
            "request validation failed",
            binding=prompt_binding(),
            issues=issues,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error_handler(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        detail = exc.detail
        message = detail if isinstance(detail, str) else "HTTP error"
        return _error_response(exc.status_code, "HTTP_ERROR", message, binding=prompt_binding())

    return app
