# VLM 厂商无关接口契约（Provider-Agnostic VLM Contract）

> 状态：**契约 + 适配器代码 + 纯 mock 契约单测 + 模型回退链（#206，2026-12-31）**。
> ⚠️ **本仓库自身尚未做真图在线调用冒烟**（待 Gemini Key 到位后补）；现有测试全部注入 stub transport，
> 零真实网络调用、零真实 VLM 调用，也不代表端到端图生 CAD 已实测。
>
> **#205 外部冒烟对账（2026-12-31）**：外部合作端 Gemini 连接器做过一次**真冒烟**——
> 1000×700 安装板工程图，`gemini-flash-lite-latest` **2.2s 读全 4/4** 工程图标注；同批
> `gemini-flash-latest` 与 `gemini-3.5-flash` 返回 **`503 UNAVAILABLE`**（high demand）。
> **仅证看图连通，不等于图纸转 PartSpec 已达标**：本仓库代码未接入该连接器、未消耗本仓库 Key，
> 也不能把这次结果计为端到端评测通过。据此本次为 Gemini 适配器补上**有序模型回退链**。

对应实现：

| 文件 | 作用 |
| --- | --- |
| `ais/llm/vlm_client.py` | `VLMProvider` 协议 + 数据结构 + `GeminiVLMClient` + `OpenAICompatVLMClient` + `UnavailableVLMClient` + `build_vlm_client()` + `check_vlm_output()` + 模型回退链 |
| `tests/unit/test_vlm_client_contract.py` | 纯 mock 契约单测（6 类必测 + 重试/安全拦截/文档约束 + 模型回退链 mock 用例） |
| `docs/VLM_PROVIDER_CONTRACT.md` | 本文件 |

本契约**不修改** `ais/llm/prompts.py`、`docs/schema/prompt_lock.m3_v2.json`、
`pyproject.toml`、`ais/api_v2_contract.py` 或任何历史报告；**零新增依赖**（只用标准库
`urllib` 与仓库既有 `ais.llm.redact` / `ais.llm.json_extract` / `ais.spec.v2_compat`）。

---

## 1. 设计目标

1. **厂商无关**：上层只依赖 `VLMProvider` 协议与统一的 `VLMResult`，可切换
   Gemini（免费线优先）与任意 OpenAI-compatible 视觉端点。
2. **证据与置信度强制**：模型输出必须是合法的 `PartSpec v2.0`，带非空 `evidence[]`；
   每个来自图片的数值必须带 `confidence`（0..1）与可解析的 `evidence_ref`。
3. **低置信必须走澄清，绝不硬猜尺寸**：`confidence < 0.80` 的 critical 项、任何未确认的
   critical 估算，一律 `needs_clarification` + `blocks_codegen=True` + `v1_spec=None`。
4. **无 Key 诚实**：没配 Key 时显式返回 `real_vlm_connected=False`，调用时抛
   `VLMNotConfiguredError`，绝不假装连通、绝不发请求。
5. **密钥与图片不泄漏**：API Key 只出现在发往厂商的请求头里；日志/异常/结果摘要里
   0 明文 Key、0 图片字节/base64。

---

## 2. 统一接口：`VLMProvider`

```python
class VLMProvider(Protocol):
    provider_name: str            # "gemini" | "openai_compatible" | "none"
    real_vlm_connected: bool      # 无 Key 时为 False
    call_count: int               # 实际发出的 HTTP 尝试次数（含重试）

    def describe(self) -> dict[str, Any]: ...
    def recognize(
        self,
        images: VLMImage | Sequence[VLMImage],
        *,
        text: str = "",
        confidence_threshold: float = 0.80,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ) -> VLMResult: ...
```

### 2.1 输入：`VLMImage`（构造即前置校验）

```python
img = VLMImage(raw_bytes, mime_type="image/png", image_id="img_001",
               view_type="dimensioned_photo", filename="front.png")
# 或从标准 RFC 4648 base64 构造（不接受 data: 前缀，超限在解码前拒绝）
img = VLMImage.from_base64(b64, "image/png", image_id="img_001")
```

前置拒绝规则（失败抛 `VLMInvalidImageError`，`code="invalid_image"`，
**不发出任何网络请求**）：

| 拒绝码 `details["rejection"]` | 条件 |
| --- | --- |
| `unsupported_media_type` | 声明 MIME 不在 `image/png` / `image/jpeg` / `image/webp`；`image/svg+xml`、`text/html`、`application/xml`、脚本等明确拒绝 |
| `file_too_large` | 单张图片 > **10 MiB**（`10 * 1024 * 1024` 字节，与 W4 上传契约一致）；`from_base64` 在解码前按长度预检 |
| `empty_image` | 0 字节 |
| `xss_content_rejected` | 无合法栅格图魔数，且前 1024 字节含 `<svg` / `<script` / `<?xml` / `<!doctype` / `<html` 等 |
| `magic_mismatch` | 文件头魔数不是 PNG/JPEG/WebP |
| `mime_magic_mismatch` | 声明 MIME 与真实魔数不一致（如 PNG 字节声明成 `image/jpeg`） |
| `invalid_metadata` | `image_id` 为空/超 100 字符、`view_type` 不在枚举内、`filename` 含 NUL |
| `invalid_base64` | `from_base64` 收到非字符串、`data:` 前缀、空白/换行或非法 base64 |

`VLMImage` 的 `repr` 不含图片字节；`metadata()` 只暴露 `image_id` / `view_type` /
`mime_type` / `size_bytes` / `sha256`。日志只记这些元数据。

### 2.2 输出：`VLMResult`

| 字段 | 说明 |
| --- | --- |
| `provider` / `model` | 实际使用的适配器与实际成功的模型名（`model` 等同 `model_used`，向后兼容） |
| `model_used` | 本次成功响应所用的模型（即回退链中最终成功的那个） |
| `model_attempted_chain` | 按尝试顺序去重保序列出的模型名，如 `["gemini-2.5-flash", "gemini-flash-lite-latest"]` |
| `model_failures` | 每个失败尝试的脱敏记录 `{model, attempt, status, code, retryable}`（不含响应正文/Key/base64，`status` 在传输层错误时为 `null`） |
| `real_vlm_connected` | 该客户端是否配置了真实凭据（`UnavailableVLMClient` 恒为 `False`） |
| `status` | `ready_to_downgrade` / `needs_clarification` / `invalid_output` |
| `blocks_codegen` | 任何非 `ready_to_downgrade` 或门禁阻塞时为 `True` |
| `spec` | 规范化后的 PartSpec v2 候选（`confirmed` 已强制 `false`） |
| `output_check` | `VLMOutputCheck`：合同违规、规范化记录、v2 校验/门禁、降级结果 |
| `clarification_questions` | 结构化澄清问题（`ClarificationQuestion.to_dict()`） |
| `downgrade` / `v1_spec` | 仅当全部门禁放行时才可能有 `v1_spec`（`downgrade_v2_to_v1` 产出） |
| `usage` / `attempts` / `finish_reason` | 厂商返回用量、实际尝试次数（含重试）、结束原因 |
| `json_repair_attempts` / `repairs_applied` | 复用 `parse_json_strict` 的显式修复计数 |
| `redacted_headers` | 请求头脱敏摘要（值一律 `sha256:<8 hex>`） |

`VLMResult.to_dict()` 是安全摘要：不含 API Key、图片字节/base64、`raw_text`。

---

## 3. 统一输出：`PartSpec v2.0` + `evidence` / `confidence` 约束

`check_vlm_output(raw_spec, confidence_threshold=0.80, expected_image_ids=...)` 是纯函数
校验（`recognize()` 内部必过此关）。模型输出先**规范化**，再同时跑：

1. **合同层**（本模块）：
   - 必须是 JSON 对象；
   - `schema_version` 缺失补 `"2.0"`，若显式非 `"2.0"` → 违规；
   - `input_mode` 缺失补 `"image"`，显式非 `image`/`text_and_image` → 违规；
   - `part_type` 缺失补 `"custom"`；`constraints` / `assumptions` / `open_questions`
     缺失补 `[]`（均为安全结构默认，并记入 `normalizations`）；
   - `evidence[]` 必须非空；每条含非空字符串 `id` 且不重复；`evidence[].image_id`
     必须命中本次传入的 `image_id`（证据可溯源到实际输入图片）；
   - `parameters[]` 必须非空，且每项 **一律 `source="image_estimate"`**：
     模型若写 `source="user"` / `"ai_default"` 直接记合同违规（视觉模型无权冒充用户值或
     默认值来绕开置信度/澄清）；
   - `constraints[]` 允许 `source="image_estimate"`（必须带 `confidence` + `evidence_ref`）
     或 `source="ai_default"`（纯工程默认，非图片读数）；不允许 `source="user"`；
   - `assumptions[]` 不允许 `source="user"`；
   - 每个 `image_estimate` 参数/约束必须有数值型 `confidence ∈ [0, 1]` 与命中
     `evidence[].id` 的 `evidence_ref`；缺失/越界/悬空 → 合同违规；
   - **`confirmed` 一律强制 `false`**（模型说 `true` 会被改回并记入 `normalizations`：
     只有用户能确认，防止模型自确认绕过澄清门禁）；
   - `estimated` 对 `image_estimate` 项强制 `true`（诚实标注为估算，不能参与「精确公差」声明）。
2. **既有门禁**：`ais.spec.v2_compat.validate_v2_spec`（v2 schema 结构校验 + v1 S1–S12 +
   v2 S13–S16）+ `downgrade_v2_to_v1`。

判定：

| 情形 | `status` | `blocks_codegen` | `v1_spec` |
| --- | --- | --- | --- |
| 有合同违规或 schema/语义错误 | `invalid_output` | `True` | `None`（`downgrade.status="invalid_v2"`） |
| 合规但存在未确认 critical 估算 / 低置信 critical 项（`confidence < 0.80`） | `needs_clarification` | `True` | `None` |
| 合规且所有阻塞项都已由用户确认（或全是次要项） | `ready_to_downgrade` | `False` | 降级后的合法 v1（通过未改动的 v1 `validate_spec`） |

**低置信绝不硬猜尺寸**：例如 critical 参数 `length` 的 `confidence=0.45`，即使模型把它标成
`confirmed=true`（会被强制改回 `false`），门禁仍返回 `needs_clarification`、
`blocks_codegen=True`、`v1_spec=None`，并给出 `ClarificationQuestion`（`reason="low_confidence"`、
含 `evidence_ref` 与建议问句）；模型给出的值原样保留、不被改写或四舍五入成「确定值」。
次要参数低置信只记 warning（标明 `estimated/low_confidence`），不阻塞；但在降级时映射为
`source="ai_default", confirmed=false` 并留溯源，不谎称已确认。

### 3.1 对接 `ais/spec/v2_compat.py` 与 `ais/spec/v2_clarify.py`

```python
from ais.llm.vlm_client import VLMImage, build_vlm_client
from ais.spec.v2_clarify import apply_clarification_reply, run_mock_clarification_session
from ais.spec import validate_spec

client = build_vlm_client()                         # 读环境变量；无 Key → UnavailableVLMClient
res = client.recognize([VLMImage(raw, "image/png", image_id="img_001")])
if res.status == "needs_clarification":
    # 结构化问题可直接交给前端/用户；含糊答复会继续被 v2_clarify 拦截
    first = res.clarification_questions[0]
    loop = apply_clarification_reply(res.spec, first.target_id, "100 mm", round_num=1)
    if loop.downgrade_result.status == "downgraded":
        errors, sem = validate_spec(loop.downgrade_result.v1_spec)   # 0 错误
```

`res.spec` 直接兼容 `validate_v2_spec` / `downgrade_v2_to_v1` /
`apply_clarification_reply` / `run_mock_clarification_session` 的入参格式，无需转换。

---

## 4. 适配器

### 4.1 `GeminiVLMClient`（免费线优先，默认）

- 端点：`{AIS_VLM_BASE_URL}/models/{AIS_VLM_MODEL}:generateContent`（每次尝试按当前模型拼 URL）
  - 默认 `base_url = https://generativelanguage.googleapis.com/v1beta`
  - 默认 `model = gemini-2.5-flash`（`AIS_VLM_MODEL` 可改，如 `gemini-2.5-pro`）
  - 回退链由 `fallback_models` / `AIS_VLM_FALLBACK_MODELS` 配置（见 §4.4）
- 鉴权：**`x-goog-api-key: <KEY>` 请求头**（Key 不进 URL，避免访问日志记录）。
- 请求体（原生 `inlineData`）：
  ```json
  {
    "systemInstruction": {"parts": [{"text": "<VLM_SYSTEM_INSTRUCTION>"}]},
    "contents": [{
      "role": "user",
      "parts": [
        {"text": "image_id=img_001 view_type=dimensioned_photo"},
        {"inlineData": {"mimeType": "image/png", "data": "<标准 base64>"}},
        {"text": "用户补充文字（仅作参考，数值仍须有图片证据与置信度）：..."},
        {"text": "请只输出一个 PartSpec v2.0 JSON 对象。"}
      ]
    }],
    "generationConfig": {"temperature": 0.0, "maxOutputTokens": 4096, "responseMimeType": "application/json"}
  }
  ```
- 响应：取 `candidates[0].content.parts[].text` 拼接；`promptFeedback.blockReason` 或
  `finishReason ∈ {SAFETY, BLOCKLIST, PROHIBITED_CONTENT, RECITATION, SPII, IMAGE_SAFETY}`
  → `VLMContentBlockedError(code="content_blocked")`，不重试。

### 4.2 `OpenAICompatVLMClient`（备用）

- 端点：`{AIS_VLM_BASE_URL}/chat/completions`（默认 `https://api.openai.com/v1`，
  默认模型 `gpt-4o-mini`，可用 `AIS_VLM_MODEL` 覆盖）。
- 鉴权：`Authorization: Bearer <KEY>`。
- 请求体：`system` 放同一份识别指令；`user.content` 为数组，每张图前有
  `{"type":"text","text":"image_id=... view_type=..."}`，图片为
  `{"type":"image_url","image_url":{"url":"data:image/png;base64,<...>"}}`（data URI）。
  需要目标端点支持 `image_url` 的 data URI 形式。
- 响应：`choices[0].message.content`（字符串或 text 分片数组）；`finish_reason="content_filter"`
  或 `message.refusal` 且无正文 → `VLMContentBlockedError`。

### 4.3 MegaSeek 备注

**MegaSeek 当前公开文档未见图片块（vision / image content block）接口，因此不作为默认
视觉后端**，本模块也**不读取、不使用 `MEGASEEK_API_KEY`**（单测覆盖：只给
`MEGASEEK_API_KEY` 时工厂必须返回 `UnavailableVLMClient` / `real_vlm_connected=False`）。
文本 LLM 路径仍可继续用 MegaSeek（见 `ais/llm/client.py`）；若日后 MegaSeek 文档明确支持
图片块，可再新增一个适配器，而不改本契约。

### 4.4 模型回退链（Model fallback chain，#205 实测经验）

**背景**：#205 外部合作端 Gemini 连接器真冒烟（1000×700 安装板工程图）中，
`gemini-flash-lite-latest` 2.2s 读全 4/4 标注，而同批 `gemini-flash-latest` /
`gemini-3.5-flash` 返回 `503 UNAVAILABLE`（high demand，瞬态、随模型而异）。因此适配器
不能把单一模型名写死，要有**有序回退链**。

配置：
- `VLMConfig.model`：链首单值，**保留向后兼容**（原单模型用法不变）。
- `VLMConfig.fallback_models: tuple[str, ...] | None`：有序备选（逗号分隔字符串也接受）。
  - `None`（未显式配置）：Gemini 用 `DEFAULT_GEMINI_FALLBACK_MODELS =
    ("gemini-flash-lite-latest", "gemini-flash-latest", "gemini-3.5-flash")`（按 #205 实测把
    唯一成功的 lite 排第一）；OpenAI-compatible 不回退（`()`）。
  - `()` / 环境变量显式空串：禁用回退，只用 `model` 单模型（旧行为）。
- `AIS_VLM_FALLBACK_MODELS`：逗号分隔覆盖，如 `gemini-flash-lite-latest,gemini-flash-latest`。
- 有效链 `config.model_chain` = `[model, *fallback_models]` 去重保序，硬截断到
  `MAX_MODEL_CHAIN_LENGTH = 4` 个不同模型。`DEFAULT_GEMINI_MODEL_CHAIN = (DEFAULT_GEMINI_MODEL, *DEFAULT_GEMINI_FALLBACK_MODELS)`。

尝试规则（硬上限写死并记录）：
- 总尝试数 `max_attempts = 1 + max_retries`（`AIS_VLM_MAX_RETRIES` 默认 **2** → 3 次；
  `MAX_RETRIES_HARD_CAP = 3` → **硬上限 4 次**，配置更大也被钳制）。
- 第 k 次尝试使用 `chain[min(k-1, len(chain)-1)]`：
  - 可重试瞬态错误（`503`、`429 RESOURCE_EXHAUSTED`、`408`、其余 5xx、超时、网络抖动）
    → 日志 `vlm_model_fallback from=<旧> to=<新> status=<码> code=<分类> attempt=k/n`，
    立即换链中下一个模型（不先死磕同一个 503 模型）。
  - 链已耗尽而预算尚余 → 重试链尾模型（指数退避 `base·2^(k-1)`，日志 `vlm_http_retry` /
    `vlm_transport_retry`）。
  - 非瞬态错误 → **立即终止、不跨模型掩盖**：`400/401/403`（`auth_error` / `client_error`，
    只发 1 次）、安全拦截（`content_blocked`）、2xx 但信封/JSON 不可解析（`response_invalid`）、
    合同违规/低置信（`invalid_output` / `needs_clarification`，不抛异常也不换模型）、
    图片前置校验失败（`invalid_image`，0 请求）。
- 审计与脱敏：成功时 `VLMResult.model_used` / `model_attempted_chain` / `model_failures` 与
  `vlm_response` 日志都显式记录链、成功模型、每个失败模型的脱敏 `status`/`code`；全部模型失败
  时抛最后一次的 `VLMHTTPError` / `VLMTransportError`，`err.details` 携带
  `model_attempted_chain`、`model_failures`、`model_used=None`、`attempts`，消息尾部带
  `(model_attempted_chain=...; failures: <model>=<status>(<code>), ...)`。正文只用于异常摘要
  并已 `redact_text` + `[IMAGE_REDACTED]`；审计字段与日志**绝不出现 Key 或图片 base64**。
- OpenAI-compatible 适配器复用同一机制：回退时重新构造 `payload.model = 当前模型`。

---

## 5. 工厂 `build_vlm_client()` 与环境变量

```python
client = build_vlm_client(env=os.environ)   # 或 env={...} 便于单测
```

选择顺序（`AIS_VLM_PROVIDER` 缺省/`auto`）：**Gemini 免费线优先**（有
`GEMINI_API_KEY` 或 `AIS_VLM_API_KEY`）→ OpenAI-compatible 备用（有
`AIS_VLM_OPENAI_API_KEY` 或 `OPENAI_API_KEY`）→ 都没有则返回 `UnavailableVLMClient`。

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `AIS_VLM_PROVIDER` | `auto` | `auto` / `gemini` / `openai_compatible` / `none` |
| `AIS_VLM_API_KEY` | 空 | 通用 Key（优先于厂商专用键） |
| `GEMINI_API_KEY` | 空 | Gemini Key（免费线优先） |
| `AIS_VLM_OPENAI_API_KEY` / `OPENAI_API_KEY` | 空 | OpenAI-compatible Key |
| `AIS_VLM_MODEL` | `gemini-2.5-flash` / `gpt-4o-mini` | 主模型（链首，可配置） |
| `AIS_VLM_FALLBACK_MODELS` | Gemini 缺省 lite→flash-latest→3.5-flash；OpenAI 空 | 逗号分隔有序回退链；显式空串=禁用回退 |
| `AIS_VLM_BASE_URL` | 见上 | 自定义端点（代理/网关/本地兼容服务） |
| `AIS_VLM_TIMEOUT_SECONDS` | `90` | 单次请求超时 |
| `AIS_VLM_MAX_OUTPUT_TOKENS` | `4096` | 输出 token 上限 |
| `AIS_VLM_MAX_RETRIES` | `2` | 首次调用后的重试次数（硬上限 3） |
| `AIS_VLM_TEMPERATURE` | `0.0` | 采样温度 |
| `AIS_VLM_RETRY_BACKOFF_SECONDS` | `0.5` | 指数退避基数（第 n 次重试等待 base·2^(n-1)） |
| `AIS_VLM_MAX_IMAGE_BYTES` | `10485760` | 图片上限（钳制在 ≤ 10 MiB） |
| `AIS_VLM_USER_AGENT` | `Mozilla/5.0 (compatible; AIDesignStudio/0.1)` | HTTP UA |

**不读取 `MEGASEEK_API_KEY`**；也不做全量环境变量扫描（避免误取其他服务密钥）。

### 5.1 无 Key 诚实状态

```python
c = build_vlm_client(env={})
c.real_vlm_connected           # False
c.describe()
# {"provider": "none", ..., "real_vlm_connected": False, "key_configured": False,
#  "status": "not_configured", "reason": "no VLM API key configured; ..."}
c.recognize(img)               # raises VLMNotConfiguredError(code="vlm_not_configured")
#  消息固定包含 "real_vlm_connected=false"；c.call_count == 0；零网络请求
```

显式选了 `AIS_VLM_PROVIDER=gemini` 但没给 Key 时同样返回 `UnavailableVLMClient`
（`describe()["requested_provider"] == "gemini"`、`real_vlm_connected == False`）。
直接构造 `GeminiVLMClient(VLMConfig(provider="gemini", model="...", api_key=""))` 时
`real_vlm_connected` 为 `False`，`recognize()` 同样抛 `VLMNotConfiguredError`。

在接入 W4 `/api/v2` 时：未配置客户端 → 会话保持 `awaiting_vlm` 且响应
`real_vlm_connected: false`（与现有 `ais/api_v2_contract.py` 契约一致）；配置后再由上层
切换，不在本模块范围内修改 API。

---

## 6. 错误分类与重试上限

| `code` | 触发 | 可重试 | 说明 |
| --- | --- | --- | --- |
| `vlm_not_configured` | 无 Key / 无模型（`VLMNotConfiguredError`） | 否 | 0 次网络调用；消息含 `real_vlm_connected=false` |
| `invalid_image` | MIME/魔数/大小/空图/SVG·HTML（`VLMInvalidImageError`） | 否 | 前置拒绝，0 次网络调用 |
| `auth_error` | HTTP 401 / 403 | 否 | Key 无效/无权限 |
| `rate_limited` | HTTP 429 | 是 | 免费线配额/限流 |
| `timeout` | HTTP 408 / 传输超时 | 是 | |
| `network_error` | DNS/连接/其他传输异常 | 是 | |
| `server_error` | HTTP 5xx | 是 | |
| `client_error` | 其他 4xx | 否 | 请求非法等 |
| `content_blocked` | 安全策略拦截（`promptFeedback.blockReason` / `finishReason` / `content_filter`） | 否 | 换图/换说法，不自动重试 |
| `response_invalid` | 2xx 但信封非 JSON、缺 `candidates[0]`/`choices[0]`、无文本、JSON 修复后仍无法解析 | 否 | 不空耗额度 |
| `output_contract_violation`（非异常，见 `status=invalid_output`） | 合法 JSON 但合同/schema 不达标 | 否 | **不抛异常**：返回 `VLMResult(status="invalid_output", blocks_codegen=True)`，`output_check.contract_violations` / `errors` 列明原因 |

重试规则：只在 **可重试** 的传输/HTTP 错误（429、408、5xx（含 `503 UNAVAILABLE`）、超时、网络）
上自动重试或换模型；`AIS_VLM_MAX_RETRIES` 默认 **2**，硬上限 `MAX_RETRIES_HARD_CAP = 3`
（配置更大也会被钳制），即最多 **1 次首调 + 3 次重试 = 4 次总尝试**。重试顺序按模型回退链
（§4.4）：第 k 次尝试用 `chain[min(k-1, len(chain)-1)]`，即优先换下一个模型，链耗尽后才重试
链尾模型；退避为 `base · 2^(attempt-1)`，可注入 `sleep_fn` 便于确定性测试。非重试错误
（401/403/400/内容拦截/JSON 无法解析/合同违规）**不跨模型回退**，按原策略立即终止或返回结果。

---

## 7. 脱敏与隐私

- `VLMConfig.api_key` 字段 `repr=False`；`safe_dict()` / `describe()` 只给
  `key_configured: bool`，**不含 Key**。
- 请求头日志只记 `redact_headers(headers)` → `{"x-goog-api-key": "sha256:<8 hex>", ...}`
  （所有值哈希，包括非敏感头）；日志只记 `provider/model/url/images/bytes/sha256/text_chars`，
  **不记请求体**（因此不记图片 base64）。
- 异常信息：HTTP 错误正文只截 300 字符并 `redact_text`（含 `sk-...`、`Bearer ...`、
  `api_key=...` 等模式）且若出现本次图片 base64 替换为 `[IMAGE_REDACTED]`；传输异常按
  同样规则脱敏。`ais.llm.vlm` logger 装有 `RedactingFilter` 做兜底。
- `VLMResult.to_dict()` 不含 `raw_text`、key、图片 base64；`redacted_headers` 只含哈希。
- 单测断言：成功请求日志、HTTP 500 回显 Key、传输异常、结果摘要、`describe()`、
  `repr(VLMConfig)` 中 **0 处出现明文 Key 或图片 base64**。

---

## 8. 提示词版本

- `VLM_PROMPT_VERSION = "vlm-part-spec-v2-v1"`（写在 `ais/llm/vlm_client.py` 的
  `VLM_SYSTEM_INSTRUCTION` 内），独立于 `ais/llm/prompts.py` 的 m3-v2 锁定提示词与
  `docs/schema/prompt_lock.m3_v2.json`，本次未改动二者。
- 指令要求：只输出 PartSpec v2.0 JSON；`evidence[]` 必须非空且 `image_id` 对得上；
  `parameters[]` 用 `source="image_estimate"` + `confidence` + `evidence_ref`；
  看不清/遮挡/无标尺必须降置信度或登记 `open_questions(reason=...)`；`confirmed=false`。

---

## 9. 验证与已知限制

- 验证命令：
  ```bash
  .venv/bin/python -m pytest -q tests/unit/test_vlm_client_contract.py \
      tests/unit/test_v2_to_v1_downgrade.py tests/unit/test_v2_clarification_loop.py
  ```
- **mock 契约测试，本仓库尚未做真图在线调用冒烟（待 Gemini Key 到位）**。真图冒烟前需要：
  用户批准使用 Gemini Key（免费线优先）→ 安全卡录入（Key 不进群、不入仓、用完擦除）→
  用 1 张带尺寸标注的样图跑 `build_vlm_client().recognize(...)`，记录原始计数/模型/用量，
  并如实报告是否为真实 VLM 输出。
- **#205 外部冒烟对账（2026-12-31，外部合作端 Gemini 连接器，非本仓库代码）**：
  - 输入：1 张 1000×700 安装板工程图；
  - `gemini-flash-lite-latest`：**2.2s 读全 4/4 工程图标注**（成功）；
  - `gemini-flash-latest`、`gemini-3.5-flash`：同批返回 **`503 UNAVAILABLE`**（high demand）；
  - 结论边界：**仅证看图连通，不等于图纸转 PartSpec 已达标**（未跑本模块的
    `check_vlm_output` / `v2_compat` 门禁，不计入端到端评测，也不替代本仓库自己的真图冒烟）。
  - 据此新增的 #206 单测（全部 mock，零真实请求）：首模型 503 → 次模型 200 回退并准确记录
    `model_used` / `model_attempted_chain` / `model_failures`；全链 503 按硬上限 4 次终止并
    诚实报错；401/403（及 400）立即终止不回退；429/超时回退但坏 JSON/合同违规/安全拦截不回退；
    回退日志、结果摘要、错误正文脱敏（无 Key、无图片 base64）。
- 已知限制：
  - 未启用 Gemini 的 `responseSchema` 严格结构化输出（当前依赖 `responseMimeType:
    application/json` + 本模块强校验 + `parse_json_strict` 计数修复）；
  - 不做流式、不做多轮对话式追问（澄清走 `ais/spec/v2_clarify.py`）；
  - 不自动重试「内容不合规 JSON」或合同违规（避免空耗额度），也不跨模型掩盖，由调用方决定
    是否重拍/重问；
  - 模型回退链默认长度 4、总尝试硬上限 4（`max_retries ≤ 3`）：默认 `max_retries=2` 下默认链
    只走到第 3 个模型（`gemini-2.5-flash → gemini-flash-lite-latest → gemini-flash-latest`），
    要把 `gemini-3.5-flash` 也纳入尝试需设 `AIS_VLM_MAX_RETRIES=3`；
  - 默认回退链来自 #205 单次外部冒烟（仅一个型号的安装板图），属于合理起点而非普适最优排序，
    可用 `AIS_VLM_FALLBACK_MODELS` 替换；
  - OpenAI-compatible 适配器依赖目标端点支持 `image_url` data URI，且默认不回退（需显式配置链）；
  - Gemini 免费线有速率/每日配额限制，真实调用受上游限额影响；
  - 图片会上传给所配置的厂商端点（Gemini / OpenAI-compatible），敏感图纸不应发给不可信端点。
