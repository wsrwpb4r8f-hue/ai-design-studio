"""W4（Phase 2.5）Web UI v2 上传/澄清 API 契约草案 —— TestClient 离线实跑单测。

⚠️ 声明：本文件是 **契约草案的 mock 确定性单测**——上传的 PNG/JPEG/WebP 字节、
   ``mock_v2_spec`` 与用户答复文本都是手写 mock 数据；不调用任何真实 VLM/LLM 或网络，
   不是端到端图生 CAD 实测，也没有浏览器 UI 渲染或真实 GPU 预览。

覆盖：
  1. ``GET /api/v2/contract``：草案标志、``m3-v4`` 锁校验摘要、W1 准确哈希（与
     ``verify_prompt_lock()`` / ``prompt_lock.m3_v4.json`` 一致）、限制值、端点清单。
  2. 上传正例：PNG（无 spec → ``awaiting_vlm``；带 ``mounting_plate_from_image.v2.json``
     mock → ``ready_to_downgrade``；带模糊低置信度 mock → ``needs_clarification``）、
     JPEG/WebP 也被接受。
  3. 安全负向：SVG/HTML 伪装 ``.png``（415）、非法扩展名/MIME（415）、MIME 与扩展名
     不一致（415）、魔数不符（415）、空文件（400）、非法 base64（400）、超 10 MiB（413）。
  4. 未知 ``session_id`` 全部 404。
  5. 澄清回路：含糊答复 422 ``ambiguous_blocked`` + ``blocks_codegen`` 且此时
     ``POST /downgrade`` 409 + ``v1_spec: null``；越界值 422 ``rejected``；明确答复通过
     后 ``POST /downgrade`` 产出合法 v1 spec（经未改动 ``ais.spec.validate_spec`` 0 错）
     + ``dropped_v2_fields`` + ``image_estimate`` 溯源 + S11 映射口径说明；多轮
     ``audit_log`` 与 ``[用户澄清 rN]`` 完整保留；历史 evidence 不被修改。
  6. 多参数部分澄清：只答一个仍 blocked，答完第二个才可降级。
  7. ``DELETE`` 后再次 ``GET`` 404。
  8. 全响应扫描：不含伪造 ``is_real_llm_benchmark``、不含服务端绝对路径泄漏，
     且每个响应都显式带 ``contract_draft_only: true`` / ``real_vlm_connected: false``。
  9. 真 ``multipart/form-data`` 上传（``python-multipart`` 后端）：正例（PNG/JPEG/WebP、
     带 ``mock_v2_spec`` 文本字段 → 降级）、反例（超大 413、SVG/HTML/XSS 415、
     扩展名/MIME/真实魔数不符 415、空文件 400、缺/多 ``file`` 字段 422、畸形
     multipart 400、``mock_v2_spec`` 非法 JSON 422、请求 Content-Type 不支持 415）；
     仍保留 JSON+base64 向后兼容路径的原有单测。
"""

from __future__ import annotations

import base64
import copy
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ais.api_v2_contract import (
    ALLOWED_MEDIA_TYPES,
    CONTRACT_VERSION,
    MAX_UPLOAD_BYTES,
    create_v2_contract_app,
)
from ais.llm.prompt_lock import DEFAULT_LOCK_PATH, sha256_file, verify_prompt_lock
from ais.spec import validate_spec
from ais.spec.schema import schema_errors

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLE_V2_PATH = REPO_ROOT / "docs" / "schema" / "examples" / "mounting_plate_from_image.v2.json"
LOCK_PATH = DEFAULT_LOCK_PATH
V1_SCHEMA_PATH = REPO_ROOT / "docs" / "schema" / "part_spec.v1.schema.json"
V2_SCHEMA_PATH = REPO_ROOT / "docs" / "schema" / "part_spec.v2.schema.json"

VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
VALID_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9"
VALID_WEBP = b"RIFF" + (20).to_bytes(4, "little") + b"WEBP" + b"VP8 " + b"\x00" * 16

SVG_PAYLOAD = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
HTML_PAYLOAD = b"<!DOCTYPE html><html><body><script>alert(1)</script></body></html>"


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def client():
    app = create_v2_contract_app()
    with TestClient(app) as tc:
        yield tc


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _example() -> dict:
    return json.loads(EXAMPLE_V2_PATH.read_text(encoding="utf-8"))


def _param(doc: dict, name: str) -> dict:
    for p in doc["parameters"]:
        if p["name"] == name:
            return p
    raise KeyError(name)


def _blurred_length(confidence: float = 0.45) -> dict:
    doc = copy.deepcopy(_example())
    p = _param(doc, "length")
    p["confidence"] = confidence
    p["confirmed"] = False
    doc["open_questions"].append(
        {
            "id": "Q1",
            "target_kind": "parameter",
            "target_id": "length",
            "question": "俯视图板长标注模糊，是否约为 100 mm？",
            "blocking": True,
            "status": "open",
            "reason": "unreadable",
        }
    )
    return doc


def _blurred_length_and_width(confidence: float = 0.45) -> dict:
    doc = copy.deepcopy(_example())
    for name in ("length", "width"):
        p = _param(doc, name)
        p["confidence"] = confidence
        p["confirmed"] = False
    doc["open_questions"].extend(
        [
            {
                "id": "Q1",
                "target_kind": "parameter",
                "target_id": "length",
                "question": "俯视图板长标注模糊，是否约为 100 mm？",
                "blocking": True,
                "status": "open",
                "reason": "unreadable",
            },
            {
                "id": "Q2",
                "target_kind": "parameter",
                "target_id": "width",
                "question": "俯视图板宽标注模糊，是否约为 60 mm？",
                "blocking": True,
                "status": "open",
                "reason": "unreadable",
            },
        ]
    )
    return doc


def _upload(
    client: TestClient,
    *,
    filename: str = "plate.png",
    content_type: str = "image/png",
    data: bytes = VALID_PNG,
    mock_v2_spec: dict | None = None,
):
    payload = {"filename": filename, "content_type": content_type, "image_base64": _b64(data)}
    if mock_v2_spec is not None:
        payload["mock_v2_spec"] = mock_v2_spec
    resp = client.post("/api/v2/sessions", json=payload)
    _assert_clean(resp)
    return resp


def _assert_clean(resp) -> None:
    """全响应检查：草案标志齐全、无伪造基准字段、无服务端绝对路径/Key 泄漏。"""
    body = resp.json()
    assert body.get("contract_draft_only") is True, body
    assert body.get("real_vlm_connected") is False, body
    text = resp.text
    assert "is_real_llm_benchmark" not in text
    # 服务端绝对路径（工作区/venv/lock 文件路径）绝不出现
    assert "/workspace" not in text
    assert str(REPO_ROOT) not in text
    assert ".venv" not in text
    assert "/home/" not in text
    assert "lock_path" not in text
    assert "prompt_lock.m3_v2.json" not in text
    assert "prompt_lock.m3_v3.json" not in text
    assert "prompt_lock.m3_v4.json" not in text
    # 绝无 API Key / 环境变量值泄漏
    assert "api_key" not in text.lower()
    assert "sk-" not in text.lower()


def _has_key(obj, key: str) -> bool:
    if isinstance(obj, dict):
        return key in obj or any(_has_key(v, key) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_key(v, key) for v in obj)
    return False


def _assert_legal_v1(v1_spec: dict) -> None:
    structural, sem = validate_spec(v1_spec)
    assert structural == [], structural
    assert sem.errors == [], [str(e) for e in sem.errors]
    assert sem.ok is True
    assert sem.blocks_codegen is False
    assert schema_errors(v1_spec) == []


# ---------------------------------------------------------------------------
# 1. GET /api/v2/contract
# ---------------------------------------------------------------------------
def test_contract_endpoint_flags_limits_and_endpoint_inventory(client):
    resp = client.get("/api/v2/contract")
    assert resp.status_code == 200
    _assert_clean(resp)
    body = resp.json()

    assert body["contract_version"] == CONTRACT_VERSION
    assert body["contract_status"] == "draft"
    assert body["contract_draft_only"] is True
    assert body["real_vlm_connected"] is False
    assert body["web_ui_render_implemented"] is False
    assert body["real_gpu_preview_implemented"] is False
    assert body["mounted_in_ais_server"] is False
    assert body["not_a_benchmark_score"] is True

    limits = body["limits"]
    assert limits["max_upload_bytes"] == MAX_UPLOAD_BYTES == 10 * 1024 * 1024
    assert limits["allowed_media_types"] == list(ALLOWED_MEDIA_TYPES) == ["image/png", "image/jpeg", "image/webp"]
    assert set(limits["allowed_extensions"]) == {".png", ".jpg", ".jpeg", ".webp"}
    assert "image/svg+xml" in limits["rejected_media_types"]
    assert "text/html" in limits["rejected_media_types"]

    endpoints = {(e["method"], e["path"]) for e in body["endpoints"]}
    assert endpoints == {
        ("GET", "/api/v2/contract"),
        ("POST", "/api/v2/sessions"),
        ("GET", "/api/v2/sessions/{session_id}"),
        ("POST", "/api/v2/sessions/{session_id}/clarify"),
        ("POST", "/api/v2/sessions/{session_id}/downgrade"),
        ("DELETE", "/api/v2/sessions/{session_id}"),
    }
    assert len(body["endpoints"]) == 6
    assert body["state_machine"]["states"] == [
        "awaiting_vlm",
        "needs_clarification",
        "ready_to_downgrade",
        "downgraded",
    ]
    error_codes = {(e["status"], e["code"]) for e in body["error_codes"]}
    for expected in [
        (400, "EMPTY_FILE"),
        (404, "SESSION_NOT_FOUND"),
        (409, "CLARIFICATION_REQUIRED"),
        (413, "FILE_TOO_LARGE"),
        (415, "MAGIC_MISMATCH"),
        (415, "XSS_CONTENT_REJECTED"),
        (422, "AMBIGUOUS_BLOCKED"),
    ]:
        assert expected in error_codes
    sec = body["security"]
    assert sec["in_memory_store_only"] is True
    assert sec["user_uploads_written_to_disk"] is False
    assert sec["default_bind_host"] == "127.0.0.1"
    assert sec["mounted_in_ais_server"] is False


def test_contract_w1_hash_binding_matches_verify_prompt_lock(client):
    resp = client.get("/api/v2/contract")
    assert resp.status_code == 200
    body = resp.json()

    verify = verify_prompt_lock()
    lock_doc = json.loads(LOCK_PATH.read_text(encoding="utf-8"))

    assert verify["ok"] is True
    assert verify["mismatches"] == []

    assert body["prompt_lock_ok"] is True
    assert body["prompt_template_version"] == "m3-v4"
    assert body["prompt_lock_id"] == verify["lock_id"] == "m3-v4-prompt-lock"
    assert body["prompt_lock_sha256"] == verify["lock_sha256"]
    assert body["prompt_lock_sha256"] == sha256_file(LOCK_PATH)
    assert body["prompt_lock_checked"] == verify["checked"]
    assert body["prompt_lock_mismatches"] == []

    assert body["part_spec_v1_schema_sha256"] == lock_doc["schema"]["sha256"]
    assert body["part_spec_v1_schema_sha256"] == sha256_file(V1_SCHEMA_PATH)
    assert body["part_spec_v2_schema_version"] == "2.0"
    assert body["part_spec_v2_schema_sha256"] == sha256_file(V2_SCHEMA_PATH)

    # 嵌套 prompt_binding 与顶层平铺字段一致，且不含 lock_path
    pb = body["prompt_binding"]
    for key in (
        "prompt_template_version",
        "prompt_lock_ok",
        "prompt_lock_sha256",
        "part_spec_v1_schema_sha256",
        "part_spec_v2_schema_version",
    ):
        assert pb[key] == body[key]
    assert "lock_path" not in pb

    # 读取契约不会改动 W1 锁
    assert verify_prompt_lock()["lock_sha256"] == verify["lock_sha256"]


# ---------------------------------------------------------------------------
# 2. Upload positive paths
# ---------------------------------------------------------------------------
def test_upload_png_without_spec_enters_awaiting_vlm(client):
    resp = _upload(client, data=VALID_PNG)
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "awaiting_vlm"
    assert body["awaiting_vlm"] is True
    assert body["v2_spec_present"] is False
    assert body["v2_spec_source"] == "none"
    assert body["open_questions"] == []
    assert body["can_downgrade"] is False
    assert body["blocks_codegen"] is True
    sid = body["session_id"]

    img = body["image"]
    assert img["filename"] == "plate.png"
    assert img["content_type"] == "image/png"
    assert img["size_bytes"] == len(VALID_PNG)
    assert img["sha256"] == __import__("hashlib").sha256(VALID_PNG).hexdigest()
    assert img["magic_verified"] is True
    assert img["magic_signature"] == "image/png"
    assert img["stored_on_disk"] is False
    assert img["raw_bytes_retained"] is False
    assert body["prompt_binding"]["prompt_template_version"] == "m3-v4"
    assert body["prompt_binding"]["prompt_lock_sha256"] == verify_prompt_lock()["lock_sha256"]

    get_resp = client.get(f"/api/v2/sessions/{sid}")
    assert get_resp.status_code == 200
    _assert_clean(get_resp)
    g = get_resp.json()
    assert g["status"] == "awaiting_vlm"
    assert g["can_downgrade"] is False
    assert g["v1_spec"] is None
    assert g["downgrade_status"] == "awaiting_vlm"

    # awaiting_vlm 时 clarify/downgrade 均 409
    c = client.post(
        f"/api/v2/sessions/{sid}/clarify",
        json={"target_kind": "parameter", "target_id": "length", "reply": "100 mm"},
    )
    assert c.status_code == 409
    _assert_clean(c)
    assert c.json()["error"]["code"] == "AWAITING_VLM"
    assert c.json()["v1_spec"] is None
    assert c.json()["blocks_codegen"] is True

    d = client.post(f"/api/v2/sessions/{sid}/downgrade")
    assert d.status_code == 409
    _assert_clean(d)
    assert d.json()["error"]["code"] == "AWAITING_VLM"
    assert d.json()["v1_spec"] is None
    assert d.json()["blocks_codegen"] is True


@pytest.mark.parametrize(
    "filename,content_type,data,expected_magic",
    [
        ("plate.png", "image/png", VALID_PNG, "image/png"),
        ("photo.jpg", "image/jpeg", VALID_JPEG, "image/jpeg"),
        ("photo.jpeg", "image/jpeg", VALID_JPEG, "image/jpeg"),
        ("scan.webp", "image/webp", VALID_WEBP, "image/webp"),
    ],
)
def test_upload_accepts_png_jpeg_webp(client, filename, content_type, data, expected_magic):
    resp = _upload(client, filename=filename, content_type=content_type, data=data)
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "awaiting_vlm"
    assert body["image"]["magic_signature"] == expected_magic
    assert body["image"]["content_type"] == content_type
    assert body["image"]["magic_verified"] is True


def test_upload_with_example_mock_spec_enters_ready_to_downgrade(client):
    resp = _upload(client, mock_v2_spec=_example())
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] in ("needs_clarification", "ready_to_downgrade")
    # 未改动的 examples/mounting_plate_from_image.v2.json 的 critical 项均已确认
    assert body["status"] == "ready_to_downgrade"
    assert body["v2_spec_present"] is True
    assert body["v2_spec_source"] == "client_mock"
    assert body["can_downgrade"] is True
    assert body["blocks_codegen"] is False
    assert body["open_questions"] == []
    assert body["rounds"] == 0

    sid = body["session_id"]
    g = client.get(f"/api/v2/sessions/{sid}")
    assert g.status_code == 200
    _assert_clean(g)
    gb = g.json()
    assert gb["status"] == "ready_to_downgrade"
    assert gb["can_downgrade"] is True
    assert gb["blocks_codegen"] is False
    assert gb["downgrade_status"] == "downgraded"  # v2_compat 对当前 spec 的降级判定
    assert gb["evidence_unchanged"] is True
    assert gb["evidence_history"] == _example()["evidence"]
    assert gb["v1_spec"] is None  # 仍需显式 POST /downgrade


def test_upload_with_blurred_mock_spec_enters_needs_clarification(client):
    resp = _upload(client, mock_v2_spec=_blurred_length())
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "needs_clarification"
    assert body["can_downgrade"] is False
    assert body["blocks_codegen"] is True
    assert [q["id"] for q in body["open_questions"]] == ["Q1"]
    assert body["open_questions"][0]["blocking"] is True
    clar = body["clarification_questions"]
    assert len(clar) == 1
    assert clar[0]["target_kind"] == "parameter"
    assert clar[0]["target_id"] == "length"
    assert clar[0]["confidence"] == 0.45
    assert clar[0]["evidence_ref"] == "E1"
    assert "length" in clar[0]["suggested_question"]
    sid = body["session_id"]

    g = client.get(f"/api/v2/sessions/{sid}").json()
    assert g["status"] == "needs_clarification"
    assert g["blocks_codegen"] is True
    assert g["can_downgrade"] is False
    assert [q["id"] for q in g["open_questions"]] == ["Q1"]


def test_upload_invalid_mock_v2_spec_returns_422(client):
    bad = _example()
    bad["schema_version"] = "1.0"  # 不满足 v2 schema const "2.0"
    resp = _upload(client, mock_v2_spec=bad)
    assert resp.status_code == 422
    body = resp.json()
    assert body["error"]["code"] == "INVALID_V2_SPEC"
    assert body["error"]["blocks_codegen"] is True
    assert body["error"]["errors"]
    assert "session_id" not in body


# ---------------------------------------------------------------------------
# 3. Security negatives
# ---------------------------------------------------------------------------
def test_reject_svg_disguised_as_png_via_magic_and_xss_guard(client):
    resp = _upload(client, filename="logo.png", content_type="image/png", data=SVG_PAYLOAD)
    assert resp.status_code == 415
    assert resp.json()["error"]["code"] == "XSS_CONTENT_REJECTED"
    assert resp.json()["error"]["declared_content_type"] == "image/png"


def test_reject_html_disguised_as_png(client):
    resp = _upload(client, filename="page.png", content_type="image/png", data=HTML_PAYLOAD)
    assert resp.status_code == 415
    assert resp.json()["error"]["code"] == "XSS_CONTENT_REJECTED"


@pytest.mark.parametrize(
    "filename,content_type,data,status,code",
    [
        ("drawing.svg", "image/svg+xml", SVG_PAYLOAD, 415, "UNSUPPORTED_EXTENSION"),
        ("notes.txt", "image/png", VALID_PNG, 415, "UNSUPPORTED_EXTENSION"),
        ("script.html", "text/html", HTML_PAYLOAD, 415, "UNSUPPORTED_EXTENSION"),
        ("plate.png", "text/html", VALID_PNG, 415, "UNSUPPORTED_MEDIA_TYPE"),
        ("plate.png", "image/svg+xml", VALID_PNG, 415, "UNSUPPORTED_MEDIA_TYPE"),
        ("plate.png", "application/octet-stream", VALID_PNG, 415, "UNSUPPORTED_MEDIA_TYPE"),
        ("plate.png", "image/jpeg", VALID_JPEG, 415, "MIME_EXTENSION_MISMATCH"),
        ("plate.jpg", "image/jpeg", VALID_PNG, 415, "MAGIC_MISMATCH"),
        ("plate.png", "image/png", b"just some plain text bytes, not an image", 415, "MAGIC_MISMATCH"),
        ("plate.png", "image/png", b"RIFF\x00\x00\x00\x00WAVEfmt ", 415, "MAGIC_MISMATCH"),
    ],
)
def test_reject_unsupported_type_mismatch_and_magic(client, filename, content_type, data, status, code):
    resp = _upload(client, filename=filename, content_type=content_type, data=data)
    assert resp.status_code == status
    body = resp.json()
    assert body["error"]["code"] == code
    assert "session_id" not in body


def test_reject_empty_file_and_invalid_base64(client):
    resp = _upload(client, data=b"")
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "EMPTY_FILE"

    r2 = client.post(
        "/api/v2/sessions",
        json={"filename": "plate.png", "content_type": "image/png", "image_base64": "!!!not-base64!!!"},
    )
    assert r2.status_code == 400
    _assert_clean(r2)
    assert r2.json()["error"]["code"] == "INVALID_BASE64"

    r3 = client.post(
        "/api/v2/sessions",
        json={
            "filename": "plate.png",
            "content_type": "image/png",
            "image_base64": "data:image/png;base64," + _b64(VALID_PNG),
        },
    )
    assert r3.status_code == 400
    _assert_clean(r3)
    assert r3.json()["error"]["code"] == "INVALID_BASE64"


def test_reject_oversize_upload_413(client):
    oversize = VALID_PNG + b"\x00" * (MAX_UPLOAD_BYTES + 1 - len(VALID_PNG))
    assert len(oversize) == MAX_UPLOAD_BYTES + 1
    resp = _upload(client, data=oversize)
    assert resp.status_code == 413
    body = resp.json()
    assert body["error"]["code"] == "FILE_TOO_LARGE"
    assert body["error"]["max_upload_bytes"] == MAX_UPLOAD_BYTES
    assert body["error"]["received_bytes"] == MAX_UPLOAD_BYTES + 1


def test_filename_path_traversal_is_stripped_and_never_echoed(client):
    resp = _upload(client, filename="../../etc/passwd.png", content_type="image/png", data=VALID_PNG)
    assert resp.status_code == 201
    body = resp.json()
    assert body["image"]["filename"] == "passwd.png"
    assert "/" not in body["image"]["filename"]
    assert ".." not in body["image"]["filename"]
    assert "/etc" not in resp.text
    _assert_clean(resp)


def test_missing_request_field_uses_clean_422_handler(client):
    resp = client.post("/api/v2/sessions", json={"filename": "a.png", "content_type": "image/png"})
    assert resp.status_code == 422
    _assert_clean(resp)
    body = resp.json()
    assert body["error"]["code"] == "INVALID_REQUEST"
    assert body["error"]["issues"]


# ---------------------------------------------------------------------------
# 4. Unknown session 404
# ---------------------------------------------------------------------------
def test_unknown_session_id_returns_404_on_all_endpoints(client):
    ghost = "does-not-exist-0000"
    for resp in [
        client.get(f"/api/v2/sessions/{ghost}"),
        client.post(
            f"/api/v2/sessions/{ghost}/clarify",
            json={"target_kind": "parameter", "target_id": "length", "reply": "100 mm"},
        ),
        client.post(f"/api/v2/sessions/{ghost}/downgrade"),
        client.delete(f"/api/v2/sessions/{ghost}"),
    ]:
        assert resp.status_code == 404
        _assert_clean(resp)
        assert resp.json()["error"]["code"] == "SESSION_NOT_FOUND"


# ---------------------------------------------------------------------------
# 5. Clarification loop (ambiguous blocked / out-of-range rejected / confirmed)
# ---------------------------------------------------------------------------
def test_clarify_unknown_target_returns_404(client):
    sid = _upload(client, mock_v2_spec=_blurred_length()).json()["session_id"]
    resp = client.post(
        f"/api/v2/sessions/{sid}/clarify",
        json={"target_kind": "parameter", "target_id": "no_such_param", "reply": "100 mm"},
    )
    assert resp.status_code == 404
    _assert_clean(resp)
    assert resp.json()["error"]["code"] == "TARGET_NOT_FOUND"


def test_clarification_loop_ambiguous_rejected_confirmed_then_downgrade(client):
    example = _example()
    create = _upload(client, mock_v2_spec=_blurred_length())
    assert create.status_code == 201
    sid = create.json()["session_id"]
    assert create.json()["status"] == "needs_clarification"

    initial = client.get(f"/api/v2/sessions/{sid}")
    assert initial.status_code == 200
    _assert_clean(initial)
    ev_hist = initial.json()["evidence_history"]
    assert ev_hist == example["evidence"]

    # --- Round 1: 含糊答复被拦 → 422 ambiguous_blocked, blocks_codegen=True ---
    r1 = client.post(
        f"/api/v2/sessions/{sid}/clarify",
        json={"target_kind": "parameter", "target_id": "length", "reply": "差不多 100 吧"},
    )
    assert r1.status_code == 422
    _assert_clean(r1)
    b1 = r1.json()
    assert b1["outcome"] == "ambiguous_blocked"
    assert b1["accepted"] is False
    assert b1["blocks_codegen"] is True
    assert b1["v1_spec"] is None
    assert b1["error"]["code"] == "AMBIGUOUS_BLOCKED"
    assert b1["round"] == 1 and b1["rounds"] == 1
    assert len(b1["audit_log"]) == 1
    assert b1["audit_entry"]["outcome"] == "ambiguous_blocked"
    assert b1["audit_entry"]["old_value"] == 100
    assert b1["audit_entry"]["new_value"] == 100
    assert b1["audit_entry"]["old_confirmed"] is False
    assert b1["audit_entry"]["new_confirmed"] is False
    assert b1["audit_entry"]["evidence_ref"] == "E1"
    assert "差不多" in b1["audit_entry"]["reason"]
    assert b1["status"] == "needs_clarification"
    assert any(q["target_id"] == "length" and q["blocking"] is True for q in b1["open_questions"])
    assert b1["clarification_questions"] and b1["clarification_questions"][0]["target_id"] == "length"
    assert b1["evidence_unchanged"] is True

    # 此时 downgrade 必须 409 + blocks_codegen=True + v1_spec=null
    d_blocked = client.post(f"/api/v2/sessions/{sid}/downgrade")
    assert d_blocked.status_code == 409
    _assert_clean(d_blocked)
    db = d_blocked.json()
    assert db["blocks_codegen"] is True
    assert db["v1_spec"] is None
    assert db["downgrade_status"] == "needs_clarification"
    assert db["error"]["code"] == "CLARIFICATION_REQUIRED"
    assert db["clarification_questions"]
    assert db["rounds"] == 1

    # --- Round 2: 越界值被拒 → 422 rejected，不写回 ---
    r2 = client.post(
        f"/api/v2/sessions/{sid}/clarify",
        json={"target_kind": "parameter", "target_id": "length", "reply": "9999 mm"},
    )
    assert r2.status_code == 422
    _assert_clean(r2)
    b2 = r2.json()
    assert b2["outcome"] == "rejected"
    assert b2["accepted"] is False
    assert b2["blocks_codegen"] is True
    assert b2["v1_spec"] is None
    assert b2["error"]["code"] == "CLARIFICATION_REJECTED"
    assert "value_rejected" in b2["audit_entry"]["reason"]
    assert "max=500" in b2["audit_entry"]["reason"]
    assert b2["audit_entry"]["new_value"] == 100  # 越界值不写回
    assert b2["audit_entry"]["new_confirmed"] is False
    assert b2["rounds"] == 2
    assert [e["outcome"] for e in b2["audit_log"]] == ["ambiguous_blocked", "rejected"]
    assert any(q["target_id"] == "length" for q in b2["open_questions"])
    assert b2["v2_spec"]["parameters"][0]["value"] == 100  # 仍是原估算值

    # 越界后 downgrade 仍 409
    d_blocked2 = client.post(f"/api/v2/sessions/{sid}/downgrade")
    assert d_blocked2.status_code == 409
    _assert_clean(d_blocked2)
    assert d_blocked2.json()["v1_spec"] is None
    assert d_blocked2.json()["blocks_codegen"] is True

    # --- Round 3: 明确答复通过 → confirmed, 可降级 ---
    r3 = client.post(
        f"/api/v2/sessions/{sid}/clarify",
        json={"target_kind": "parameter", "target_id": "length", "reply": "确认，改为 120 mm"},
    )
    assert r3.status_code == 200
    _assert_clean(r3)
    b3 = r3.json()
    assert b3["outcome"] == "confirmed"
    assert b3["accepted"] is True
    assert b3["blocks_codegen"] is False
    assert b3["can_downgrade"] is True
    assert b3["status"] == "ready_to_downgrade"
    assert b3["downgrade_status"] == "downgraded"
    assert b3["rounds"] == 3
    assert [e["outcome"] for e in b3["audit_log"]] == ["ambiguous_blocked", "rejected", "confirmed"]
    assert [e["round"] for e in b3["audit_log"]] == [1, 2, 3]
    assert b3["audit_entry"]["old_value"] == 100
    assert b3["audit_entry"]["new_value"] == 120
    assert b3["audit_entry"]["new_confirmed"] is True
    assert b3["audit_entry"]["evidence_ref"] == "E1"
    assert b3["evidence_unchanged"] is True
    assert b3["v2_spec"]["evidence"] == example["evidence"]  # 历史证据不被修改
    assert "v1_spec" in b3 and b3["v1_spec"] is None
    # [用户澄清 rN] 留痕
    trail = b3["clarification_assumptions"]
    assert any(a["text"].startswith("[用户澄清 r3]") and "length" in a["text"] and "120" in a["text"] for a in trail)
    # 原始 image_estimate 溯源仍在 v2 侧
    length_v2 = next(p for p in b3["v2_spec"]["parameters"] if p["name"] == "length")
    assert length_v2["source"] == "image_estimate"  # v2 侧不改 source
    assert length_v2["confirmed"] is True
    assert length_v2["value"] == 120
    assert length_v2["confidence"] == 0.45
    assert length_v2["evidence_ref"] == "E1"

    # GET 会话状态与审计轨迹
    g = client.get(f"/api/v2/sessions/{sid}")
    assert g.status_code == 200
    _assert_clean(g)
    gb = g.json()
    assert gb["status"] == "ready_to_downgrade"
    assert gb["rounds"] == 3
    assert [e["outcome"] for e in gb["audit_log"]] == ["ambiguous_blocked", "rejected", "confirmed"]
    assert gb["audit_log"][0]["raw_reply"] == "差不多 100 吧"
    assert gb["audit_log"][1]["raw_reply"] == "9999 mm"
    assert gb["audit_log"][2]["raw_reply"] == "确认，改为 120 mm"
    assert gb["evidence_history"] == example["evidence"]
    assert gb["evidence_unchanged"] is True
    assert gb["can_downgrade"] is True
    assert gb["blocks_codegen"] is False
    assert gb["v1_spec"] is None

    # --- POST /downgrade 成功：合法 v1 + dropped_v2_fields + 溯源 ---
    d = client.post(f"/api/v2/sessions/{sid}/downgrade")
    assert d.status_code == 200
    _assert_clean(d)
    db = d.json()
    assert db["status"] == "downgraded"
    assert db["downgrade_status"] == "downgraded"
    assert db["blocks_codegen"] is False
    assert db["errors"] == []

    v1 = db["v1_spec"]
    assert isinstance(v1, dict)
    _assert_legal_v1(v1)
    assert v1["schema_version"] == "1.0"
    assert "input_mode" not in v1 and "evidence" not in v1
    v1_length = next(p for p in v1["parameters"] if p["name"] == "length")
    assert v1_length["value"] == 120
    assert v1_length["source"] == "user"  # S11 映射
    assert v1_length["confirmed"] is True
    for p in v1["parameters"] + v1["constraints"]:
        for forbidden in ("confidence", "estimated", "evidence_ref", "estimate_note"):
            assert forbidden not in p, (p.get("name") or p.get("id"), forbidden)
    v1_corner = next(p for p in v1["parameters"] if p["name"] == "corner_r")
    assert v1_corner["source"] == "ai_default" and v1_corner["confirmed"] is False

    dropped = db["dropped_v2_fields"]
    assert db["dropped_v2_field_count"] == len(dropped) > 0
    dropped_fields = {d_["field"] for d_ in dropped}
    assert {"confidence", "estimated", "evidence_ref", "estimate_note", "source", "input_mode", "evidence"} <= dropped_fields
    assert any(
        d_["path"] == "$.parameters[length].confidence" and d_["value"] == 0.45 for d_ in dropped
    )
    assert any(
        d_["path"] == "$.parameters[length].source" and d_["value"] == "image_estimate" for d_ in dropped
    )
    assert any(
        d_["path"] == "$.parameters[length].evidence_ref" and d_["value"] == "E1" for d_ in dropped
    )

    assert db["image_estimate_provenance_preserved"] is True
    prov = db["image_estimate_provenance"]
    assert prov
    assert any("[用户澄清 r3]" in a["text"] for a in prov)
    assert any(
        "图生估算溯源" in a["text"] and "confidence=" in a["text"] and "evidence_ref=E1" in a["text"]
        for a in prov
    )
    assert any("[用户澄清 r3]" in a["text"] for a in v1["assumptions"])

    note = db["s11_mapping_note"]
    assert "S11" in note
    assert "不是" in note and "用户实测" in note
    assert "source=user/confirmed=true" in note

    v1_val = db["v1_validation"]
    assert v1_val["ok"] is True
    assert v1_val["structural_errors"] == []
    assert v1_val["semantic_errors"] == []
    assert v1_val["blocks_codegen"] is False

    assert db["evidence_unchanged"] is True
    assert db["evidence_history"] == example["evidence"]
    assert [e["outcome"] for e in db["audit_log"]] == ["ambiguous_blocked", "rejected", "confirmed"]

    # GET 已降级会话
    g2 = client.get(f"/api/v2/sessions/{sid}").json()
    assert g2["status"] == "downgraded"
    assert g2["v1_spec"] == v1
    assert g2["can_downgrade"] is False
    assert g2["blocks_codegen"] is False
    assert g2["downgrade_status"] == "downgraded"
    assert g2["rounds"] == 3
    assert g2["evidence_unchanged"] is True

    # 再次 POST /downgrade 幂等
    d2 = client.post(f"/api/v2/sessions/{sid}/downgrade")
    assert d2.status_code == 200
    _assert_clean(d2)
    assert d2.json()["v1_spec"] == v1


def test_multi_parameter_clarification_requires_all_blocking_resolved(client):
    create = _upload(client, mock_v2_spec=_blurred_length_and_width())
    assert create.status_code == 201
    body = create.json()
    assert body["status"] == "needs_clarification"
    assert {q["id"] for q in body["open_questions"]} == {"Q1", "Q2"}
    assert {q["target_id"] for q in body["clarification_questions"]} == {"length", "width"}
    sid = body["session_id"]

    # 只确认 length，仍剩下 width 未确认 → 仍 blocked
    r1 = client.post(
        f"/api/v2/sessions/{sid}/clarify",
        json={"target_kind": "parameter", "target_id": "length", "reply": "110 mm"},
    )
    assert r1.status_code == 200
    _assert_clean(r1)
    b1 = r1.json()
    assert b1["outcome"] == "confirmed"
    assert b1["blocks_codegen"] is True
    assert b1["can_downgrade"] is False
    assert b1["status"] == "needs_clarification"
    assert [q["target_id"] for q in b1["open_questions"]] == ["width"]
    assert [q["target_id"] for q in b1["clarification_questions"]] == ["width"]

    d1 = client.post(f"/api/v2/sessions/{sid}/downgrade")
    assert d1.status_code == 409
    _assert_clean(d1)
    assert d1.json()["v1_spec"] is None
    assert d1.json()["clarification_questions"][0]["target_id"] == "width"

    # 确认 width → 全解 → 可降级
    r2 = client.post(
        f"/api/v2/sessions/{sid}/clarify",
        json={"target_kind": "parameter", "target_id": "width", "reply": "65 mm"},
    )
    assert r2.status_code == 200
    _assert_clean(r2)
    b2 = r2.json()
    assert b2["outcome"] == "confirmed"
    assert b2["blocks_codegen"] is False
    assert b2["can_downgrade"] is True
    assert b2["rounds"] == 2
    assert [e["outcome"] for e in b2["audit_log"]] == ["confirmed", "confirmed"]
    trail = b2["clarification_assumptions"]
    assert any(a["text"].startswith("[用户澄清 r1]") and "length" in a["text"] for a in trail)
    assert any(a["text"].startswith("[用户澄清 r2]") and "width" in a["text"] for a in trail)

    d2 = client.post(f"/api/v2/sessions/{sid}/downgrade")
    assert d2.status_code == 200
    _assert_clean(d2)
    v1 = d2.json()["v1_spec"]
    _assert_legal_v1(v1)
    assert next(p for p in v1["parameters"] if p["name"] == "length")["value"] == 110
    assert next(p for p in v1["parameters"] if p["name"] == "width")["value"] == 65
    assert d2.json()["rounds"] == 2


# ---------------------------------------------------------------------------
# 6. DELETE
# ---------------------------------------------------------------------------
def test_delete_session_then_get_returns_404(client):
    sid = _upload(client).json()["session_id"]
    assert client.get(f"/api/v2/sessions/{sid}").status_code == 200

    d = client.delete(f"/api/v2/sessions/{sid}")
    assert d.status_code == 200
    _assert_clean(d)
    body = d.json()
    assert body["deleted"] is True
    assert body["session_id"] == sid

    g = client.get(f"/api/v2/sessions/{sid}")
    assert g.status_code == 404
    _assert_clean(g)
    assert g.json()["error"]["code"] == "SESSION_NOT_FOUND"

    d2 = client.delete(f"/api/v2/sessions/{sid}")
    assert d2.status_code == 404
    assert d2.json()["error"]["code"] == "SESSION_NOT_FOUND"


# ---------------------------------------------------------------------------
# 7. All responses: no fake benchmark flag, no server abs path leak
# ---------------------------------------------------------------------------
def test_no_fake_benchmark_flag_or_server_path_in_any_response(client):
    responses = []
    responses.append(client.get("/api/v2/contract"))
    responses.append(_upload(client))  # awaiting_vlm
    responses.append(client.post(f"/api/v2/sessions/{responses[-1].json()['session_id']}/downgrade"))

    create = _upload(client, mock_v2_spec=_blurred_length())
    responses.append(create)
    sid = create.json()["session_id"]
    responses.append(client.get(f"/api/v2/sessions/{sid}"))
    responses.append(
        client.post(
            f"/api/v2/sessions/{sid}/clarify",
            json={"target_kind": "parameter", "target_id": "length", "reply": "差不多"},
        )
    )
    responses.append(client.post(f"/api/v2/sessions/{sid}/downgrade"))
    responses.append(
        client.post(
            f"/api/v2/sessions/{sid}/clarify",
            json={"target_kind": "parameter", "target_id": "length", "reply": "120 mm"},
        )
    )
    responses.append(client.post(f"/api/v2/sessions/{sid}/downgrade"))
    responses.append(client.get("/api/v2/sessions/unknown-id"))
    responses.append(client.delete(f"/api/v2/sessions/{sid}"))
    responses.append(client.get(f"/api/v2/sessions/{sid}"))
    responses.append(client.post("/api/v2/sessions", json={"filename": "a.png"}))

    seen_statuses = set()
    for resp in responses:
        seen_statuses.add(resp.status_code)
        text = resp.text
        assert "is_real_llm_benchmark" not in text, text[:200]
        assert "/workspace" not in text, text[:200]
        assert str(REPO_ROOT) not in text, text[:200]
        assert ".venv" not in text, text[:200]
        assert "lock_path" not in text, text[:200]
        body = resp.json()
        assert body.get("contract_draft_only") is True, body
        assert body.get("real_vlm_connected") is False, body
        # 没有任何响应声称分数/基准（递归检查键名）
        assert not _has_key(body, "is_real_llm_benchmark")
        assert not _has_key(body, "benchmark_score")

    # 确认覆盖了成功与主要错误状态
    assert {200, 201, 404, 409, 422} <= seen_statuses


# ---------------------------------------------------------------------------
# 8. Real multipart/form-data upload (python-multipart backend)
# ---------------------------------------------------------------------------
def _multipart_upload(
    client: TestClient,
    *,
    filename: str = "plate.png",
    content_type: str = "image/png",
    data: bytes = VALID_PNG,
    mock_v2_spec: dict | str | None = None,
    field_name: str = "file",
):
    files = {field_name: (filename, data, content_type)}
    form_data = {}
    if mock_v2_spec is not None:
        form_data["mock_v2_spec"] = (
            mock_v2_spec if isinstance(mock_v2_spec, str) else json.dumps(mock_v2_spec)
        )
    resp = client.post("/api/v2/sessions", files=files, data=form_data)
    _assert_clean(resp)
    return resp


def test_multipart_upload_png_enters_awaiting_vlm(client):
    resp = _multipart_upload(client, data=VALID_PNG)
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "awaiting_vlm"
    assert body["awaiting_vlm"] is True
    assert body["v2_spec_present"] is False
    assert body["v2_spec_source"] == "none"
    assert body["can_downgrade"] is False
    assert body["blocks_codegen"] is True
    assert body["open_questions"] == []

    img = body["image"]
    assert img["filename"] == "plate.png"
    assert img["extension"] == ".png"
    assert img["content_type"] == "image/png"
    assert img["size_bytes"] == len(VALID_PNG)
    assert img["sha256"] == __import__("hashlib").sha256(VALID_PNG).hexdigest()
    assert img["magic_verified"] is True
    assert img["magic_signature"] == "image/png"
    assert img["stored_on_disk"] is False
    assert img["raw_bytes_retained"] is False
    assert body["prompt_binding"]["prompt_template_version"] == "m3-v4"

    sid = body["session_id"]
    g = client.get(f"/api/v2/sessions/{sid}")
    assert g.status_code == 200
    _assert_clean(g)
    assert g.json()["status"] == "awaiting_vlm"
    assert g.json()["image"] == img


def test_multipart_and_json_paths_produce_identical_image_metadata(client):
    mp = _multipart_upload(client, data=VALID_JPEG, filename="photo.jpg", content_type="image/jpeg")
    js = _upload(client, filename="photo.jpg", content_type="image/jpeg", data=VALID_JPEG)
    assert mp.status_code == 201 and js.status_code == 201
    assert mp.json()["image"] == js.json()["image"]


@pytest.mark.parametrize(
    "filename,content_type,data,expected_magic",
    [
        ("plate.png", "image/png", VALID_PNG, "image/png"),
        ("photo.jpg", "image/jpeg", VALID_JPEG, "image/jpeg"),
        ("photo.jpeg", "image/jpeg", VALID_JPEG, "image/jpeg"),
        ("scan.webp", "image/webp", VALID_WEBP, "image/webp"),
    ],
)
def test_multipart_accepts_png_jpeg_webp(client, filename, content_type, data, expected_magic):
    resp = _multipart_upload(client, filename=filename, content_type=content_type, data=data)
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "awaiting_vlm"
    assert body["image"]["magic_signature"] == expected_magic
    assert body["image"]["content_type"] == content_type
    assert body["image"]["magic_verified"] is True


def test_multipart_with_example_mock_spec_ready_to_downgrade_and_downgrades(client):
    resp = _multipart_upload(client, mock_v2_spec=_example())
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "ready_to_downgrade"
    assert body["v2_spec_present"] is True
    assert body["v2_spec_source"] == "client_mock"
    assert body["can_downgrade"] is True
    assert body["blocks_codegen"] is False
    sid = body["session_id"]
    g = client.get(f"/api/v2/sessions/{sid}")
    assert g.status_code == 200
    _assert_clean(g)
    assert g.json()["v2_spec"]["schema_version"] == "2.0"

    d = client.post(f"/api/v2/sessions/{sid}/downgrade")
    assert d.status_code == 200
    _assert_clean(d)
    assert d.json()["status"] == "downgraded"
    assert d.json()["v1_validation"]["ok"] is True
    _assert_legal_v1(d.json()["v1_spec"])


def test_multipart_with_blurred_mock_spec_clarify_then_downgrade(client):
    create = _multipart_upload(client, mock_v2_spec=_blurred_length())
    assert create.status_code == 201
    body = create.json()
    assert body["status"] == "needs_clarification"
    assert [q["id"] for q in body["open_questions"]] == ["Q1"]
    sid = body["session_id"]

    r = client.post(
        f"/api/v2/sessions/{sid}/clarify",
        json={"target_kind": "parameter", "target_id": "length", "reply": "确认，改为 120 mm"},
    )
    assert r.status_code == 200
    _assert_clean(r)
    assert r.json()["outcome"] == "confirmed"
    assert r.json()["can_downgrade"] is True

    d = client.post(f"/api/v2/sessions/{sid}/downgrade")
    assert d.status_code == 200
    _assert_clean(d)
    _assert_legal_v1(d.json()["v1_spec"])


def test_multipart_rejects_oversize_upload_413(client):
    oversize = VALID_PNG + b"\x00" * (MAX_UPLOAD_BYTES + 1 - len(VALID_PNG))
    assert len(oversize) == MAX_UPLOAD_BYTES + 1
    resp = _multipart_upload(client, data=oversize)
    assert resp.status_code == 413
    body = resp.json()
    assert body["error"]["code"] == "FILE_TOO_LARGE"
    assert body["error"]["max_upload_bytes"] == MAX_UPLOAD_BYTES
    assert body["error"]["received_bytes"] == MAX_UPLOAD_BYTES + 1
    assert "session_id" not in body


def test_multipart_rejects_svg_and_html_disguised_as_png(client):
    r_svg = _multipart_upload(client, filename="logo.png", content_type="image/png", data=SVG_PAYLOAD)
    assert r_svg.status_code == 415
    assert r_svg.json()["error"]["code"] == "XSS_CONTENT_REJECTED"
    assert r_svg.json()["error"]["declared_content_type"] == "image/png"
    assert "session_id" not in r_svg.json()

    r_html = _multipart_upload(client, filename="page.png", content_type="image/png", data=HTML_PAYLOAD)
    assert r_html.status_code == 415
    assert r_html.json()["error"]["code"] == "XSS_CONTENT_REJECTED"


@pytest.mark.parametrize(
    "filename,content_type,data,status,code",
    [
        ("drawing.svg", "image/svg+xml", SVG_PAYLOAD, 415, "UNSUPPORTED_EXTENSION"),
        ("notes.txt", "image/png", VALID_PNG, 415, "UNSUPPORTED_EXTENSION"),
        ("script.html", "text/html", HTML_PAYLOAD, 415, "UNSUPPORTED_EXTENSION"),
        ("plate.png", "text/html", VALID_PNG, 415, "UNSUPPORTED_MEDIA_TYPE"),
        ("plate.png", "image/svg+xml", VALID_PNG, 415, "UNSUPPORTED_MEDIA_TYPE"),
        ("plate.png", "image/jpeg", VALID_JPEG, 415, "MIME_EXTENSION_MISMATCH"),
        ("plate.png", "image/png", VALID_JPEG, 415, "MAGIC_MISMATCH"),  # 真魔数是 JPEG 却声明 PNG
        ("plate.jpg", "image/jpeg", VALID_PNG, 415, "MAGIC_MISMATCH"),
        ("plate.png", "image/png", b"just some plain text bytes, not an image", 415, "MAGIC_MISMATCH"),
        ("plate.png", "image/png", b"RIFF\x00\x00\x00\x00WAVEfmt ", 415, "MAGIC_MISMATCH"),
    ],
)
def test_multipart_rejects_unsupported_type_mismatch_and_magic(
    client, filename, content_type, data, status, code
):
    resp = _multipart_upload(client, filename=filename, content_type=content_type, data=data)
    assert resp.status_code == status
    body = resp.json()
    assert body["error"]["code"] == code
    assert "session_id" not in body


def test_multipart_rejects_empty_file_400(client):
    resp = _multipart_upload(client, data=b"")
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "EMPTY_FILE"
    assert "session_id" not in resp.json()


def test_multipart_filename_path_traversal_is_stripped(client):
    resp = _multipart_upload(client, filename="../../etc/passwd.png", content_type="image/png", data=VALID_PNG)
    assert resp.status_code == 201
    body = resp.json()
    assert body["image"]["filename"] == "passwd.png"
    assert "/etc" not in resp.text
    _assert_clean(resp)


def test_multipart_missing_wrong_or_duplicate_file_field_422(client):
    # 错误的文件字段名
    r_wrong = _multipart_upload(client, field_name="image")
    assert r_wrong.status_code == 422
    assert r_wrong.json()["error"]["code"] == "INVALID_REQUEST"
    assert r_wrong.json()["error"]["issues"][0]["loc"] == ["body", "image"]

    # 重复的 file 字段
    r_dup = client.post(
        "/api/v2/sessions",
        files=[("file", ("a.png", VALID_PNG, "image/png")), ("file", ("b.png", VALID_PNG, "image/png"))],
    )
    assert r_dup.status_code == 422
    _assert_clean(r_dup)
    assert r_dup.json()["error"]["code"] == "INVALID_REQUEST"

    # 根本没有 file 分段（只有文本字段）
    boundary = "----w4testboundary"
    raw_body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="mock_v2_spec"\r\n\r\n'
        "{}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    r_none = client.post(
        "/api/v2/sessions",
        content=raw_body,
        headers={"content-type": f"multipart/form-data; boundary={boundary}"},
    )
    assert r_none.status_code == 422
    _assert_clean(r_none)
    assert r_none.json()["error"]["code"] == "INVALID_REQUEST"
    assert r_none.json()["error"]["issues"][0]["loc"] == ["body", "file"]


def test_multipart_malformed_body_returns_clean_invalid_multipart_400(client):
    # 缺 boundary 参数
    r_missing_boundary = client.post(
        "/api/v2/sessions",
        content=b"--garbage--",
        headers={"content-type": "multipart/form-data"},
    )
    assert r_missing_boundary.status_code == 400
    _assert_clean(r_missing_boundary)
    assert r_missing_boundary.json()["error"]["code"] == "INVALID_MULTIPART"

    # boundary 存在但正文畸形
    r_bad_body = client.post(
        "/api/v2/sessions",
        content=b"not a multipart body at all",
        headers={"content-type": "multipart/form-data; boundary=----w4bad"},
    )
    assert r_bad_body.status_code == 400
    _assert_clean(r_bad_body)
    assert r_bad_body.json()["error"]["code"] == "INVALID_MULTIPART"


def test_multipart_invalid_mock_v2_spec_json_422(client):
    r_bad_json = _multipart_upload(client, mock_v2_spec="{not json")
    assert r_bad_json.status_code == 422
    assert r_bad_json.json()["error"]["code"] == "INVALID_V2_SPEC"
    assert r_bad_json.json()["error"]["blocks_codegen"] is True
    assert r_bad_json.json()["error"]["errors"]

    r_not_object = _multipart_upload(client, mock_v2_spec="[1, 2, 3]")
    assert r_not_object.status_code == 422
    assert r_not_object.json()["error"]["code"] == "INVALID_V2_SPEC"

    bad = _example()
    bad["schema_version"] = "1.0"
    r_invalid_spec = _multipart_upload(client, mock_v2_spec=bad)
    assert r_invalid_spec.status_code == 422
    assert r_invalid_spec.json()["error"]["code"] == "INVALID_V2_SPEC"
    assert "session_id" not in r_invalid_spec.json()


def test_unsupported_request_content_type_415(client):
    resp = client.post(
        "/api/v2/sessions",
        content=b"filename=plate.png",
        headers={"content-type": "text/plain"},
    )
    assert resp.status_code == 415
    _assert_clean(resp)
    body = resp.json()
    assert body["error"]["code"] == "UNSUPPORTED_REQUEST_CONTENT_TYPE"
    assert body["error"]["received_content_type"] == "text/plain"
    assert body["error"]["allowed_request_content_types"] == ["multipart/form-data", "application/json"]


def test_contract_metadata_advertises_multipart_upload(client):
    body = client.get("/api/v2/contract").json()
    limits = body["limits"]
    assert limits["upload_encodings_supported"] == ["multipart/form-data", "application/json"]
    assert limits["multipart_file_field"] == "file"
    assert limits["multipart_mock_spec_field"] == "mock_v2_spec"
    assert "multipart/form-data" in limits["upload_encoding"]
    assert "application/json" in limits["upload_encoding"]
    assert limits["multipart_parser"].startswith("python-multipart 0.0.37 (Apache-2.0)")

    codes = {(e["status"], e["code"]) for e in body["error_codes"]}
    assert (400, "INVALID_MULTIPART") in codes
    assert (415, "UNSUPPORTED_REQUEST_CONTENT_TYPE") in codes
    sec = body["security"]
    assert sec["user_uploads_written_to_disk"] is False
    assert "SpooledTemporaryFile" in sec["multipart_parser_transient_spool"]

