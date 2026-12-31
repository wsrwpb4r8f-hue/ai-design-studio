# Web UI v2 上传 / 澄清 API 契约草案（Phase 2.5 · W4）

> **状态**：**契约草案（contract draft only）** —— 可执行的离线骨架，仅用于 `TestClient` 单测与后续 Phase 2 实现对接。
> **明确声明**：
> - `contract_draft_only: true`
> - `real_vlm_connected: false` —— **零真实 VLM/LLM/网络调用**；`mock_v2_spec` 是手写 mock 数据，不是 VLM 输出。
> - **未做**浏览器 UI 渲染与真实 GPU 预览。
> - **未挂载**进 `ais/server.py`（不改变任何既有运行时）。
> - 本契约不产生也不伪造任何基准分数（响应中不存在 `is_real_llm_benchmark` 字段）。
>
> **落地文件**（W4 初版仅新增以下 3 个文件，未改任何既有文件；后续 W4 multipart 升级只在原边界内修改了 `pyproject.toml` 与 `THIRD_PARTY_NOTICES.md`）：
> - `docs/WEB_UI_V2_API_CONTRACT.md`（本文档）
> - `ais/api_v2_contract.py`（独立 `APIRouter` + `create_v2_contract_app()` 工厂 + 内存 `SessionStore`）
> - `tests/unit/test_w4_v2_api_contract.py`（`fastapi.testclient.TestClient` 实跑单测）

---

## 1. 版本与绑定哈希（对齐当前 `m3-v4` 锁；历史 `m3-v3` / `m3-v2` 快照保留不动）

契约版本：`web-ui-v2-api-contract-draft-1`

每次构造契约/会话响应时，都会实时调用 `ais.llm.prompt_lock.verify_prompt_lock()` 并读取
`docs/schema/prompt_lock.m3_v4.json`，带出下列绑定字段（与当前锁一致，单测直接对照
`verify_prompt_lock()` 验证）：

| 字段 | 值（当前仓库实测） | 说明 |
|---|---|---|
| `prompt_template_version` | `m3-v4` | 当前锁定的 prompt 版本 |
| `prompt_lock_id` | `m3-v4-prompt-lock` | 锁文件 `lock_id` |
| `prompt_lock_ok` | `true` | `verify_prompt_lock()["ok"]` |
| `prompt_lock_sha256` | `94518a2818d278ee173c9f2198c3c66d44b58960f8250ddae1653a2feaa3d067` | `verify_prompt_lock()["lock_sha256"]`（锁文件规范化后的 SHA-256） |
| `part_spec_v1_schema_sha256` | `962e10ca994cee22a264a27500573f62368b5e73ec353f956fa25e4920ae77cc` | 锁文件 `schema.sha256`（`part_spec.v1.schema.json`） |
| `part_spec_v2_schema_version` | `2.0` | `docs/schema/part_spec.v2.schema.json` 的 `schema_version.const` |
| `part_spec_v2_schema_sha256` | `5ca47b055af90fc915bb873135006b4078e1bdadd92c3cf9f106074afa078469` | `docs/schema/part_spec.v2.schema.json` 规范化 SHA-256 |

哈希算法：`sha256`；规范化：`Unicode NFC; CRLF/CR -> LF; UTF-8 without BOM`。

**响应中绝不出现** `verify_prompt_lock()` 的绝对 `lock_path`，也不返回任何服务端路径、API Key 或环境变量值。
`prompt_lock_mismatches` 只保留 `{target, reason}` 摘要；锁校验失败时 `prompt_lock_ok` 为 `false`、`prompt_lock_mismatch_count > 0`。

---

## 2. 状态机

```
POST /sessions（有效图片，无 mock_v2_spec）
        └─▶ awaiting_vlm                （real_vlm_connected=false，只有 sha256 图像元数据）

POST /sessions（有效图片 + mock_v2_spec，存在 blocking 门禁）
        └─▶ needs_clarification        （blocks_codegen=true，open_questions/clarification_questions 非空）

POST /sessions（有效图片 + mock_v2_spec，无 blocking 门禁）
        └─▶ ready_to_downgrade         （can_downgrade=true；仍须显式 POST /downgrade 才产出 v1_spec）

needs_clarification ──POST /clarify（含糊/越界，HTTP 422）──▶ needs_clarification
needs_clarification ──POST /clarify（明确确认且全部 blocking 已解）──▶ ready_to_downgrade
ready_to_downgrade  ──POST /downgrade（成功）──▶ downgraded
downgraded          ──再次成功 clarify──▶ ready_to_downgrade | needs_clarification（旧 v1_spec 失效）
```

- 会话仅存在于内存 `SessionStore`（每个 app 实例独立，进程退出即清空）。
- `v1_spec` 只在 `POST /downgrade` 成功时返回并存入会话；`POST /clarify` 的成功响应只报告
  `can_downgrade/downgrade_status`，`v1_spec` 固定为 `null`。
- 所有响应顶层都带 `contract_draft_only: true`、`real_vlm_connected: false`；会话/契约响应
  另带 `prompt_binding`。

---

## 3. 端点清单（6 个）

基础路径 `/api/v2`。工厂：

```python
from fastapi.testclient import TestClient
from ais.api_v2_contract import create_v2_contract_app

client = TestClient(create_v2_contract_app())
```

若要复用 `router`（`ais.api_v2_contract.router`）挂到自己的 app，需自行设置
`app.state.v2_store = SessionStore()` 与 `app.state.v2_max_upload_bytes = 10 * 1024 * 1024`。

### 3.1 `GET /api/v2/contract`

返回契约版本、`m3-v4` 锁校验摘要（见 §1）、限制值、端点清单、状态机、错误码表、安全约束、
草案声明。关键字段：

```json
{
  "contract_version": "web-ui-v2-api-contract-draft-1",
  "contract_status": "draft",
  "contract_draft_only": true,
  "real_vlm_connected": false,
  "web_ui_render_implemented": false,
  "real_gpu_preview_implemented": false,
  "mounted_in_ais_server": false,
  "prompt_template_version": "m3-v4",
  "prompt_lock_id": "m3-v4-prompt-lock",
  "prompt_lock_ok": true,
  "prompt_lock_sha256": "94518a28…3d067",
  "part_spec_v1_schema_sha256": "962e10ca…e77cc",
  "part_spec_v2_schema_version": "2.0",
  "part_spec_v2_schema_sha256": "5ca47b05…78469",
  "prompt_binding": { "…": "同上（嵌套镜像）" },
  "limits": {
    "max_upload_bytes": 10485760,
    "max_upload_mib": 10,
    "allowed_media_types": ["image/png", "image/jpeg", "image/webp"],
    "allowed_extensions": [".jpeg", ".jpg", ".png", ".webp"],
    "rejected_media_types": ["image/svg+xml", "text/html", "application/xhtml+xml", "application/xml", "text/xml", "application/javascript", "text/javascript"],
    "upload_encodings_supported": ["multipart/form-data", "application/json"],
    "multipart_file_field": "file",
    "multipart_mock_spec_field": "mock_v2_spec",
    "multipart_parser": "python-multipart 0.0.37 (Apache-2.0) via Starlette request.form()",
    "confidence_threshold": 0.8,
    "session_storage": "in-memory SessionStore only (cleared on process exit)"
  },
  "endpoints": [ { "method": "GET", "path": "/api/v2/contract", "summary": "…" }, "… 共 6 项" ],
  "state_machine": { "states": ["awaiting_vlm", "needs_clarification", "ready_to_downgrade", "downgraded"], "transitions": ["…"] },
  "error_codes": [ { "status": 400, "code": "EMPTY_FILE", "meaning": "…" }, "…" ],
  "security": { "in_memory_store_only": true, "user_uploads_written_to_disk": false, "default_bind_host": "127.0.0.1", "svg_html_script_rejected": true }
}
```

### 3.2 `POST /api/v2/sessions` → `201`

**上传编码**（两条路径走完全相同的校验语义，优先用 `multipart/form-data`）：

- **首选：真 `multipart/form-data`**（由 `python-multipart` 0.0.37、Apache-2.0 解析，经 Starlette `request.form()`）：
  - 文件字段名固定为 `file`（**恰好 1 个**），`filename` 与 `Content-Type` 取自该分段头；
  - 可选文本字段 `mock_v2_spec`：一个 JSON 对象字符串（仅契约测试用，**不是真实 VLM 输出**）；
  - 业务错误码与 JSON 路径一致（`415` 扩展名/MIME/魔数/XSS、`413` 超大、`400` 空文件）；
    协议层错误：缺 `file` 字段 / 多 `file` 字段 / 文件字段名不对 → `422 INVALID_REQUEST`；
    multipart 请求体畸形（缺 boundary、分段头非法）→ `400 INVALID_MULTIPART`；
    `mock_v2_spec` 不是合法 JSON 对象 → `422 INVALID_V2_SPEC`。
- **向后兼容：`application/json` + 标准 base64**（RFC 4648，不带 `data:` 前缀、不含空白/换行）：

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `filename` | string(≤255) | 是 | 只取 basename（剥离 `/`、`\` 路径）；扩展名须为 `.png/.jpg/.jpeg/.webp` |
| `content_type` | string | 是 | 仅 `image/png`、`image/jpeg`、`image/webp` |
| `image_base64` | string | 是 | 原始图像字节的标准 base64 |
| `mock_v2_spec` | object \| null | 否 | 仅契约测试用：手写 mock PartSpec v2.0（**不是真实 VLM 输出**） |

- 请求 `Content-Type` 既不是 `multipart/form-data` 也不是 `application/json` → `415 UNSUPPORTED_REQUEST_CONTENT_TYPE`。

**校验顺序与规则**（任一失败即拒绝，不创建会话）：

1. 文件名：空/`..`/NUL/超 200 字符 → `400 INVALID_FILENAME`；取 basename，防路径穿越。
2. 扩展名不在白名单 → `415 UNSUPPORTED_EXTENSION`（含 `.svg`/`.html`/`.txt`）。
3. 声明 MIME 不在白名单（或为 `image/svg+xml`/`text/html`/XML/JS）→ `415 UNSUPPORTED_MEDIA_TYPE`。
4. 声明 MIME 与扩展名不一致（如 `.png` 声明 `image/jpeg`）→ `415 MIME_EXTENSION_MISMATCH`。
5. （仅 JSON 路径）base64 非法 / 带 `data:` 前缀 / 含空白 → `400 INVALID_BASE64`；base64 文本长度预检超限 → `413 FILE_TOO_LARGE`。
6. 字节数 > 10 MiB（`10 * 1024 * 1024`）→ `413 FILE_TOO_LARGE`（multipart 路径先看 `UploadFile.size`，最多只读 `max+1` 字节）；0 字节 → `400 EMPTY_FILE`。
7. **真实文件头魔数**必须命中且与声明 MIME 一致：
   - PNG `\x89PNG\r\n\x1a\n`，JPEG `\xff\xd8\xff`，WebP `RIFF....WEBP`（偏移 8–11 为 `WEBP`）；
   - 魔数命中但类型不符 → `415 MAGIC_MISMATCH`；
   - 魔数为空：若前 1024 字节含 `<svg`/`<script`/`<?xml`/`<!doctype`/`<html` 等 → `415 XSS_CONTENT_REJECTED`，否则 `415 MAGIC_MISMATCH`。

**成功响应**（`201`，`2xx` 均带 `contract_draft_only: true`、`real_vlm_connected: false`）：

```json
{
  "session_id": "1ebf0934…（32 位 hex）",
  "status": "awaiting_vlm | needs_clarification | ready_to_downgrade",
  "image": {
    "filename": "plate.png",
    "extension": ".png",
    "content_type": "image/png",
    "size_bytes": 72,
    "sha256": "…",
    "magic_verified": true,
    "magic_signature": "image/png",
    "stored_on_disk": false,
    "raw_bytes_retained": false
  },
  "awaiting_vlm": true,
  "v2_spec_present": false,
  "v2_spec_source": "none | client_mock",
  "open_questions": [],
  "clarification_questions": [],
  "rounds": 0,
  "audit_log": [],
  "can_downgrade": false,
  "blocks_codegen": true,
  "prompt_binding": { "prompt_template_version": "m3-v4", "prompt_lock_sha256": "…", "…": "…" },
  "contract_draft_only": true,
  "real_vlm_connected": false
}
```

- **无 `mock_v2_spec`** → `status = "awaiting_vlm"`，明确 `real_vlm_connected: false`，不产生任何 spec/追问。
- **带 `mock_v2_spec`**：先跑 `ais.spec.v2_compat.validate_v2_spec`；有结构/语义错误 → `422 INVALID_V2_SPEC`（不创建会话）。
  通过后：有 blocking 澄清门禁 → `needs_clarification`（`open_questions` + `clarification_questions` 非空，`blocks_codegen: true`）；
  无 blocking → `ready_to_downgrade`（`can_downgrade: true`）。
  仓库自带 `docs/schema/examples/mounting_plate_from_image.v2.json` 因 critical 项均已确认，会进入
  `ready_to_downgrade`；把 `length` 改为 `confirmed=false, confidence=0.45` 并加 `Q1` 后进入 `needs_clarification`。

### 3.3 `GET /api/v2/sessions/{session_id}` → `200` / `404`

返回：`status`、`image`、`v2_spec`（当前副本）、`v2_spec_present/source`、`open_questions`（当前 `status=="open"` 的问题）、
`clarification_questions`（`v2_compat` 生成的结构化追问）、`audit_log`（完整多轮）、`rounds`、
`can_downgrade`、`blocks_codegen`、`downgrade_status`、`clarification_assumptions`（`[用户澄清 rN]` 留痕）、
`evidence_history`、`evidence_unchanged`、`warnings`、`gate_issues`、`errors`、`v1_spec`（仅已降级时非空）、
`prompt_binding`、`contract_draft_only`、`real_vlm_connected`。

`downgrade_status` 由真实 `downgrade_v2_to_v1()` 实时判定：`awaiting_vlm` / `needs_clarification` /
`invalid_v2` / `downgraded`（已可降级）。

### 3.4 `POST /api/v2/sessions/{session_id}/clarify`

请求体：

```json
{ "target_kind": "parameter | constraint", "target_id": "length", "reply": "确认，改为 120 mm" }
```

复用 `ais.spec.v2_clarify.apply_clarification_reply()`（`round_num = 会话已有轮数 + 1`，阈值 `0.80`）。
**每轮都会写 `audit_log`**（`round / target_kind / target_id / raw_reply / outcome / old_value / new_value /
old_confirmed / new_confirmed / reason / evidence_ref`），明确确认时在 v2 `assumptions` 追加
`[用户澄清 rN] …` 并保留原 `confidence/evidence_ref/estimate_note`；**历史 `evidence[]` 不被修改**
（`evidence_unchanged: true`）。`v2_clarify` 深拷贝入参，回写只作用于会话内副本。

| `outcome` | HTTP | 关键字段 |
|---|---|---|
| `confirmed` | `200` | `accepted: true`、`blocks_codegen`（是否仍被其他 blocking 项阻塞）、`can_downgrade`、`status`、`downgrade_status`、`rounds`、`audit_log`、`v2_spec`、`clarification_assumptions`、`v1_spec: null` |
| `ambiguous_blocked` | `422` | `error.code: AMBIGUOUS_BLOCKED`、`accepted: false`、`blocks_codegen: true`、`v1_spec: null`、`open_questions` 仍 open+blocking、`audit_log` 已追加本轮、`v2_spec` 值/confirmed 未变 |
| `rejected`（越界/非法数值） | `422` | `error.code: CLARIFICATION_REJECTED`、`audit_entry.reason` 含 `value_rejected`（如高于 `max`/低于 `min`、`min_wall<=0`）、`accepted: false`、`blocks_codegen: true`、`v1_spec: null`、不写回 |

- `awaiting_vlm`（无 v2 spec）→ `409`，`error.code: AWAITING_VLM`，`v1_spec: null`。
- `target_id` 不存在 → `404 TARGET_NOT_FOUND`（不增加轮数、不写 audit）。
- 若会话之前已 `downgraded`，新的成功 clarify 会把 `v1_spec` 清空并要求重新 `POST /downgrade`。

示例（含糊被拦，`422`）：

```json
{
  "session_id": "…", "outcome": "ambiguous_blocked", "accepted": false,
  "reason": "uncertain_phrasing: 含含糊措辞「差不多」，绝不能擅自当作已确认",
  "round": 1, "rounds": 1, "audit_entry": { "outcome": "ambiguous_blocked", "old_value": 100, "new_value": 100, "evidence_ref": "E1" },
  "audit_log": [ "…" ], "status": "needs_clarification", "downgrade_status": "needs_clarification",
  "blocks_codegen": true, "can_downgrade": false, "v1_spec": null,
  "open_questions": [ { "id": "Q1", "target_kind": "parameter", "target_id": "length", "blocking": true, "status": "open" } ],
  "error": { "code": "AMBIGUOUS_BLOCKED", "message": "…" },
  "contract_draft_only": true, "real_vlm_connected": false,
  "prompt_binding": { "prompt_template_version": "m3-v4", "…": "…" }
}
```

### 3.5 `POST /api/v2/sessions/{session_id}/downgrade`

复用 `ais.spec.v2_compat.downgrade_v2_to_v1()`。无请求体。

**未解决 blocking 问题时 → `409 Conflict`**（不产出 v1）：

```json
{
  "session_id": "…", "status": "needs_clarification", "downgrade_status": "needs_clarification",
  "blocks_codegen": true, "v1_spec": null,
  "error": { "code": "CLARIFICATION_REQUIRED", "message": "blocking clarification items are still unresolved; POST /clarify first" },
  "clarification_questions": [ { "target_kind": "parameter", "target_id": "length", "suggested_question": "…" } ],
  "open_questions": [ "…" ], "errors": [], "warnings": [ "…" ], "rounds": 1, "audit_log": [ "…" ],
  "contract_draft_only": true, "real_vlm_connected": false
}
```

（`v2 spec` 非法时为 `409`、`status: "invalid_v2"`、`error.code: INVALID_V2_SPEC`；`awaiting_vlm` 时 `409`、`error.code: AWAITING_VLM`，同样 `blocks_codegen: true` + `v1_spec: null`。）

**全部 blocking 澄清解决后 → `200`**：

```json
{
  "session_id": "…", "status": "downgraded", "downgrade_status": "downgraded", "blocks_codegen": false,
  "v1_spec": { "schema_version": "1.0", "…": "经未改动 ais.spec.validate_spec 复核 0 错" },
  "dropped_v2_fields": [ { "path": "$.parameters[length].confidence", "field": "confidence", "value": 0.45, "reason": "…" }, "…" ],
  "dropped_v2_field_count": 33,
  "image_estimate_provenance": [ { "id": "A3", "text": "图生估算溯源：参数 length=120 mm 原为 v2 source=image_estimate（confidence=0.45，…，evidence_ref=E1，…）…", "source": "ai_default", "affects": ["length"] } ],
  "image_estimate_provenance_preserved": true,
  "s11_mapping_note": "v2→v1 映射口径说明（S11）：… 已确认的图生估算项被映射为 source=user/confirmed=true … 这是 v1 S11 约束下的映射取舍，**不是**把图生估算冒充成用户实测值或用户原话 …",
  "v1_validation": { "schema_validator": "…", "structural_errors": [], "semantic_errors": [], "blocks_codegen": false, "ok": true },
  "warnings": [ "…" ], "errors": [], "rounds": 3, "audit_log": [ "…" ],
  "evidence_history": [ "…" ], "evidence_unchanged": true,
  "contract_draft_only": true, "real_vlm_connected": false
}
```

降级口径（真实复用 `v2_compat`，未改其逻辑）：

- `schema_version → "1.0"`，移除顶层 `input_mode` / `evidence`（原值记入 `dropped_v2_fields`）。
- 已确认的 `image_estimate` 参数/约束 → `source="user", confirmed=true`；未确认的次要估算 → `source="ai_default", confirmed=false`。
  **这是 v1 S11 语义约束下的映射口径，不是用户实测值**（`s11_mapping_note` 与 `assumptions` 溯源逐条说明）。
- `confidence / estimated / evidence_ref / estimate_note` 全部移除并记入 `dropped_v2_fields`，同时在 `assumptions`
  追加 `图生估算溯源：…` 文本，绝不静默丢弃。
- `v1_spec` 由**未改动**的 `ais.spec.validate_spec`（结构 + S1–S12）复核，`v1_validation.ok` 为 `true` 且 0 错。

### 3.6 `DELETE /api/v2/sessions/{session_id}` → `200` / `404`

```json
{ "session_id": "…", "deleted": true, "contract_draft_only": true, "real_vlm_connected": false, "prompt_binding": { "…": "…" } }
```

删除后再次 `GET` / `clarify` / `downgrade` / `DELETE` 均返回 `404 SESSION_NOT_FOUND`。

---

## 4. 错误码表

统一错误体：`{"error": {"code": "...", "message": "...", "…details"}, "contract_draft_only": true, "real_vlm_connected": false, "prompt_binding": {...}}`
（`clarify` 的 422 与 `downgrade` 的 409 同时是结构化业务结果，顶层直接带 `outcome/blocks_codegen/v1_spec` 等字段，并在 `error.code` 给出下表错误码。）

| HTTP | `error.code` | 触发条件 |
|---|---|---|
| 400 | `INVALID_FILENAME` | 文件名为空 / `.` / `..` / 含 NUL / 超 200 字符 |
| 400 | `EMPTY_FILE` | 上传字节为 0 |
| 400 | `INVALID_BASE64` | `image_base64` 非法、带 `data:` 前缀或含空白/换行（仅 JSON 路径） |
| 400 | `INVALID_MULTIPART` | multipart/form-data 请求体畸形（缺 boundary、分段头非法、字段数超限） |
| 404 | `SESSION_NOT_FOUND` | `session_id` 不存在（从未创建或已 DELETE） |
| 404 | `TARGET_NOT_FOUND` | `clarify` 的 `target_id` 不在当前 v2 spec 的参数/约束中 |
| 409 | `AWAITING_VLM` | 会话是 `awaiting_vlm`（无 v2 spec）时调用 `clarify`/`downgrade` |
| 409 | `CLARIFICATION_REQUIRED` | `downgrade` 被未解决 blocking 澄清项拦截（`blocks_codegen: true`、`v1_spec: null`） |
| 409 | `INVALID_V2_SPEC` | `downgrade` 时当前 v2 spec 无效（`status: invalid_v2`） |
| 413 | `FILE_TOO_LARGE` | 图像 > 10 MiB（`10 * 1024 * 1024` 字节） |
| 415 | `UNSUPPORTED_EXTENSION` | 扩展名不在 `.png/.jpg/.jpeg/.webp`（含 `.svg`/`.html`/`.txt` 等） |
| 415 | `UNSUPPORTED_MEDIA_TYPE` | 声明 MIME 不在 `image/png`、`image/jpeg`、`image/webp`（含 `image/svg+xml`、`text/html`、XML、JS） |
| 415 | `MIME_EXTENSION_MISMATCH` | 声明 MIME 与扩展名不一致 |
| 415 | `MAGIC_MISMATCH` | 真实文件头魔数不是允许的栅格图格式，或与声明 MIME 不一致 |
| 415 | `XSS_CONTENT_REJECTED` | 内容为 SVG/XML/HTML/脚本（含伪装 `.png` 的载荷） |
| 415 | `UNSUPPORTED_REQUEST_CONTENT_TYPE` | 请求 `Content-Type` 既不是 `multipart/form-data` 也不是 `application/json`（错误里带 `allowed_request_content_types`） |
| 422 | `INVALID_V2_SPEC` | `POST /sessions` 的 `mock_v2_spec` 未通过 v2 结构/语义校验，或 multipart 下不是合法 JSON 对象（返回 `errors` 明细，不创建会话） |
| 422 | `AMBIGUOUS_BLOCKED` | `clarify` 答复含糊/不确定（`outcome: ambiguous_blocked`，未确认、保持阻塞） |
| 422 | `CLARIFICATION_REJECTED` | `clarify` 答复数值越界/非法（`outcome: rejected`，不写回、保持阻塞） |
| 422 | `INVALID_REQUEST` | 请求体字段校验失败（JSON 字段缺失/类型错，或 multipart 缺/多个/错名 `file` 字段；`issues` 明细） |

---

## 5. 安全约束

| 约束 | 实现 |
|---|---|
| 仅内存存储 | `SessionStore` 为进程内 dict；不写文件、不写数据库；进程退出即清空 |
| 不落盘用户上传原图 | 校验后仅保留 `filename`（basename）、`content_type`、`extension`、`size_bytes`、`sha256`、`magic_verified`；**原始字节不保留**（`stored_on_disk: false`、`raw_bytes_retained: false`）。注意：Starlette 解析 `multipart/form-data` 时会把超过 1 MiB 的文件分段放进临时 `SpooledTemporaryFile`，在 `form.close()`（请求处理结束）后即删除——这是解析器行为，不是本服务保存上传文件 |
| 只绑 `127.0.0.1` | 契约声明 `default_bind_host: "127.0.0.1"`；本模块不启动服务器，宿主服务须沿用本地回环绑定 |
| 禁 SVG 防 XSS/脚本 | 扩展名、MIME、魔数三层拒绝 `.svg`/`image/svg+xml`/XML/HTML/`<script>`（`415`） |
| 魔数强校验 | PNG `\x89PNG\r\n\x1a\n`、JPEG `\xff\xd8\xff`、WebP `RIFF....WEBP`，且必须与声明 MIME 一致 |
| 体积上限 | 10 MiB（JSON：base64 长度预检 + 解码后字节数双重检查；multipart：先看 `UploadFile.size`，最多读 `max+1` 字节再查；`413`） |
| 不泄露 Key/服务端路径 | 响应不含 API Key、环境变量值、仓库绝对路径、prompt lock 文件路径（单测全响应扫描 `/workspace`、`str(REPO_ROOT)`、`.venv`、`lock_path`、`is_real_llm_benchmark`） |
| 不修改历史证据 | `clarify` 只改会话内 v2 spec 副本的 `confirmed/value/note/assumptions/open_questions`；`evidence_history` 快照与 `evidence_unchanged` 标志可核对 |
| 不含糊猜测 | 含糊答复由真实 `v2_clarify` 判定 `ambiguous_blocked`，绝不自动置 `confirmed=true` |
| 未挂载既有服务 | `ais/server.py` 未改，`APIRouter` 独立；契约响应 `mounted_in_ais_server: false` |

---

## 6. 诚实标注（验收口径）

- 本契约是 **Phase 2.5 W4 的 API 契约草案 + 可执行骨架**，不是生产运行时；**仅契约草案**。
- **零真实 VLM/LLM 调用、零网络**；`real_vlm_connected: false` 贯穿所有响应；`awaiting_vlm` 明确表示真实图片→v2 spec 尚未接入。
- **新增的唯一运行时依赖是 `python-multipart>=0.0.37,<0.1`**（已装 0.0.37，`License-Expression: Apache-2.0`，wheel `python_multipart-0.0.37-py3-none-any.whl`，零传递依赖），已登记在 `pyproject.toml` 与 `THIRD_PARTY_NOTICES.md` §2，用于真 `multipart/form-data` 解析；`scripts/license_scan.py` 仍 PASS（0 GPL/AGPL）。
- **未挂载进 `ais/server.py`**；**未做**浏览器 UI 渲染与真实 GPU 预览。
- 单测中的 `mock_v2_spec`、PNG/JPEG/WebP 字节、用户答复均为手写 mock 数据；降级产出的 v1 spec 只证明复用链路（真实 `v2_clarify`/`v2_compat`/`validate_spec`）的确定性正确，不代表真实图生 CAD 端到端实测。
- `POST /api/v2/sessions` 现以真 `multipart/form-data` 为主上传编码（文件字段 `file`，可选文本字段 `mock_v2_spec`），并保留 `application/json` + `image_base64` 向后兼容路径；两条路径共用同一套校验语义（扩展名/MIME/真实魔数/10 MiB/拒 SVG·HTML·脚本）。
