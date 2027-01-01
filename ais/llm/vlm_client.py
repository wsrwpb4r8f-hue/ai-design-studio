"""厂商无关的 VLM（视觉模型）图片识别接口契约 + Gemini / OpenAI-compatible 适配器。

⚠️ 声明
--------
本模块**只实现接口契约与请求/响应适配层**；配套单测
``tests/unit/test_vlm_client_contract.py`` 是**纯 mock 契约测试**（注入 stub transport，
零真实网络调用、零真实 VLM 调用）。本仓库自身**尚未做真图在线调用冒烟**（待 Gemini Key 到位）。
#205（2026-12-31）外部合作端 Gemini 连接器的真冒烟（1000×700 安装板工程图：
``gemini-flash-lite-latest`` 2.2s 读全 4/4 标注；同批 ``gemini-flash-latest`` 与
``gemini-3.5-flash`` 返回 ``503 UNAVAILABLE`` high demand）**仅证看图连通，不等于图纸转
PartSpec 已达标**；根据这次实测，本模块补上有序**模型回退链**（见下）。

设计要点（详见 ``docs/VLM_PROVIDER_CONTRACT.md``）
--------------------------------------------------
* 厂商无关的 ``VLMProvider`` 协议：``describe()`` 报告状态（绝不含 API Key），
  ``recognize(images, text=...)`` 返回统一的 ``VLMResult``。
* ``GeminiVLMClient``：Gemini 原生 ``inlineData`` base64 图片块，免费线优先，
  默认模型 ``gemini-2.5-flash``（``AIS_VLM_MODEL`` 可配置）；API Key 放
  ``x-goog-api-key`` 请求头（绝不进 URL）。
* **有序模型回退链（model fallback chain）**：``VLMConfig.model`` 仍是链首单值（向后兼容），
  ``fallback_models`` 是有序备选（缺省为 ``DEFAULT_GEMINI_FALLBACK_MODELS``——按 #205 实测把
  ``gemini-flash-lite-latest`` 排第一，可用 ``AIS_VLM_FALLBACK_MODELS`` 覆盖或置空禁用）；
  有效链 ``config.model_chain`` = 去重保序、最长 ``MAX_MODEL_CHAIN_LENGTH`` 个模型。
  仅对**可重试瞬态错误**（503/429/408/5xx/超时/网络抖动）按链顺序换下一个模型；
  **非瞬态错误**（400/401/403、信封/JSON 不可解析、安全拦截、合同违规、图片校验失败）
  按原策略立即处理、不跨模型掩盖。总尝试数 = ``1 + max_retries``（默认 3，硬上限 4）。
  ``VLMResult`` 与错误 ``details`` 显式记录 ``model_used``、``model_attempted_chain``、
  ``model_failures``（每个失败模型的脱敏状态码/分类），绝不记录 Key 或图片 base64。
* ``OpenAICompatVLMClient``：``image_url`` data URI 备用适配器（``/chat/completions``）。
* ``build_vlm_client()``：**无 Key 时返回显式 ``real_vlm_connected=False`` 的
  ``UnavailableVLMClient``**，调用 ``recognize()`` 诚实抛 ``VLMNotConfiguredError``，
  绝不假装连通、绝不发请求。**不读取、不使用 ``MEGASEEK_API_KEY``**（MegaSeek 当前
  文档未见图片块，不作默认视觉后端）。
* 输出强校验：模型返回的 JSON 必须通过 ``check_vlm_output()`` ——
  ``evidence[]`` 非空且 ``evidence_ref`` 可解析；``parameters[]`` 一律
  ``source="image_estimate"`` 且带 ``confidence``/``evidence_ref``；
  ``confirmed`` 强制为 ``false``（只有用户能确认）；随后交给既有
  ``ais.spec.v2_compat.validate_v2_spec`` / ``downgrade_v2_to_v1`` 门禁：
  低置信（<0.80）critical 项或任何未确认 critical 估算 → ``needs_clarification``、
  ``blocks_codegen=True``、``v1_spec=None``，**绝不硬猜尺寸**；可安全对接
  ``ais.spec.v2_clarify.apply_clarification_reply`` / ``run_mock_clarification_session``。
* 脱敏：API Key 只出现在请求头里（不打印）；请求头日志只记 ``sha256:<8 hex>``；
  不打印/记录任何图片字节或 base64；异常正文里出现的 Key 与图片 base64 一律替换为
  ``[REDACTED]`` / ``[IMAGE_REDACTED]``；``VLMConfig`` 的 ``repr`` 与 ``safe_dict()``
  不含 Key。

零新依赖：只用标准库（``urllib``/``base64``/``hashlib``/``json``/``logging``）与仓库既有
纯函数模块（``ais.llm.redact``、``ais.llm.json_extract``、``ais.spec.v2_compat``）。
不修改 ``ais/llm/prompts.py`` 与 ``docs/schema/prompt_lock.m3_v2.json``；本模块的识别
指令是独立提示词 ``VLM_PROMPT_VERSION = "vlm-part-spec-v2-v1"``。
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence, runtime_checkable

from ais.llm.client import DEFAULT_USER_AGENT
from ais.llm.json_extract import JSONParseError, parse_json_strict
from ais.llm.redact import collect_secrets, install_redacting_filter, redact_headers, redact_text
from ais.spec.v2_compat import (
    DEFAULT_CONFIDENCE_THRESHOLD,
    ClarificationQuestion,
    DowngradeResult,
    V2ValidationResult,
    downgrade_v2_to_v1,
    validate_v2_spec,
)

__all__ = [
    "ALLOWED_IMAGE_MIME_TYPES",
    "ALLOWED_VIEW_TYPES",
    "DEFAULT_GEMINI_BASE_URL",
    "DEFAULT_GEMINI_FALLBACK_MODELS",
    "DEFAULT_GEMINI_MODEL",
    "DEFAULT_GEMINI_MODEL_CHAIN",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_OPENAI_BASE_URL",
    "DEFAULT_OPENAI_MODEL",
    "GEMINI_RESPONSE_SCHEMA",
    "GEMINI_RESPONSE_SCHEMA_EXPERIMENTAL",
    "GeminiVLMClient",
    "GeminiVLMProvider",
    "LIVE_VLM_NOT_AUTHORIZED_CODE",
    "LIVE_VLM_PROVIDER_ERROR_CODE",
    "LiveVLMAdapter",
    "LiveVLMProvider",
    "MAX_IMAGE_BYTES",
    "MAX_MODEL_CHAIN_LENGTH",
    "MAX_RETRIES_HARD_CAP",
    "OpenAICompatVLMClient",
    "REJECTED_IMAGE_MIME_TYPES",
    "UnavailableVLMClient",
    "VLMAuditRecord",
    "VLMLiveAdapterError",
    "VLMLiveAdapterResult",
    "VLMLiveNotAuthorizedError",
    "VLMLiveProviderError",
    "VLMProviderRequest",
    "VLMProviderResponse",
    "VLM_CONTRACT_VERSION",
    "VLM_PROMPT_VERSION",
    "VLM_PROMPT_VERSION_V2_V2",
    "VLM_PROMPT_VERSION_V2_V3",
    "VLM_PROMPT_VERSION_V2_V4",
    "VLM_SYSTEM_INSTRUCTION_V2_V2",
    "VLM_SYSTEM_INSTRUCTION_V2_V3",
    "VLM_SYSTEM_INSTRUCTION_V2_V4",
    "VLMSemanticFinding",
    "VLMSemanticReport",
    "VLMConfig",
    "VLMConfigError",
    "VLMContentBlockedError",
    "VLMError",
    "VLMHTTPError",
    "VLMImage",
    "VLMInvalidImageError",
    "VLMNotConfiguredError",
    "VLMOutputCheck",
    "VLMProvider",
    "VLMRepairResult",
    "VLMResponseError",
    "VLMResult",
    "VLMTransportError",
    "VLMAttemptRecord",
    "build_gemini_vlm_provider",
    "build_vlm_client",
    "build_vlm_repair_messages",
    "check_vlm_output",
    "check_vlm_semantics",
    "classify_http_status",
    "run_vlm_with_one_repair",
    "sniff_image_magic",
    "validate_vlm_image",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
LOGGER_NAME = "ais.llm.vlm"
VLM_CONTRACT_VERSION = "vlm-provider-contract-1"
VLM_PROMPT_VERSION = "vlm-part-spec-v2-v1"

#: 与 W4 上传契约一致：单张图片硬上限 10 MiB（超限前置拒绝，绝不发给厂商）。
MAX_IMAGE_BYTES = 10 * 1024 * 1024
ALLOWED_IMAGE_MIME_TYPES: tuple[str, ...] = ("image/png", "image/jpeg", "image/webp")
REJECTED_IMAGE_MIME_TYPES: tuple[str, ...] = (
    "image/svg+xml",
    "text/html",
    "application/xhtml+xml",
    "application/xml",
    "text/xml",
    "application/javascript",
    "text/javascript",
)
ALLOWED_VIEW_TYPES: tuple[str, ...] = (
    "front",
    "top",
    "right",
    "left",
    "bottom",
    "back",
    "iso",
    "dimensioned_photo",
    "section",
    "other",
)

DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"  # 免费线优先，可用 AIS_VLM_MODEL 覆盖
#: #205 实测（2026-12-31，外部合作端 Gemini 连接器，1000×700 安装板工程图）：
#: ``gemini-flash-lite-latest`` 2.2s 读全 4/4 标注；同批 ``gemini-flash-latest`` 与
#: ``gemini-3.5-flash`` 返回 ``503 UNAVAILABLE``（high demand）。默认回退链据此把
#: lite 排在第一位，但始终可配置（``VLMConfig.fallback_models`` /
#: ``AIS_VLM_FALLBACK_MODELS``），不是写死的唯一模型名。
DEFAULT_GEMINI_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-flash-lite-latest",
    "gemini-flash-latest",
    "gemini-3.5-flash",
)
DEFAULT_GEMINI_MODEL_CHAIN: tuple[str, ...] = (DEFAULT_GEMINI_MODEL, *DEFAULT_GEMINI_FALLBACK_MODELS)
MAX_MODEL_CHAIN_LENGTH = 4  # 有效链（model + fallbacks）最多 4 个不同模型，超出截断
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"

DEFAULT_TIMEOUT_SECONDS = 90.0
DEFAULT_MAX_OUTPUT_TOKENS = 4096
DEFAULT_MAX_RETRIES = 2  # 首次调用之后最多再重试 2 次（总尝试 ≤ 3）
MAX_RETRIES_HARD_CAP = 3  # 硬上限：最多再重试 3 次（总尝试 ≤ 4），配置更大也被钳制
DEFAULT_TEMPERATURE = 0.0
DEFAULT_RETRY_BACKOFF_SECONDS = 0.5
MAX_USER_TEXT_CHARS = 2000
MAX_FILENAME_CHARS = 200
MAX_IMAGE_ID_CHARS = 100

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_RIFF_TAG = b"RIFF"
_WEBP_TAG = b"WEBP"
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

#: Gemini 内容被安全策略拦截的 finishReason（不重试，不是网络错误）。
_BLOCKED_GEMINI_FINISH_REASONS = frozenset(
    {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "RECITATION", "SPII", "IMAGE_SAFETY"}
)

#: 独立于 m3-v2 锁定提示词的 VLM 识别指令（只要求 PartSpec v2.0 JSON + evidence/confidence）。
VLM_SYSTEM_INSTRUCTION = (
    "你是工程图/产品照片转 CAD 规格的视觉识别器。只输出一个 PartSpec v2.0 JSON 对象，"
    "不要输出 Markdown 代码围栏或任何解释文字。\n"
    "硬性规则：\n"
    "1. schema_version 固定为 \"2.0\"；input_mode 为 \"image\"（仅图片）或 \"text_and_image\"（图片+用户补充文字）。\n"
    "2. 必须给出非空 evidence[]：每条含 id（如 \"E1\"、\"E2\"）、image_id（必须与输入图片的 image_id 一致）、"
    "view_type（front/top/right/left/bottom/back/iso/dimensioned_photo/section/other 之一），"
    "可选 bbox_norm（x1/y1/x2/y2 均在 0..1 且 x2>x1、y2>y1）与 note（≤300 字）。\n"
    "3. parameters[] 中每个数值一律 source=\"image_estimate\"，并必须带 confidence（0.0..1.0 小数）、"
    "evidence_ref（必须命中 evidence[].id）与 estimate_note（估算依据，≤300 字）。"
    "constraints[] 中来自图片的约束用 source=\"image_estimate\" 并带同样的 confidence/evidence_ref；"
    "纯工程默认约束（非图片读数）可用 source=\"ai_default\"（不带 confidence）。\n"
    f"4. 严禁把图上看不清、被遮挡、多视图冲突或无标尺的尺寸猜成高置信度：读不准就把 confidence 标到 "
    f"{DEFAULT_CONFIDENCE_THRESHOLD:.2f} 以下，并在 open_questions 登记 "
    "blocking=true、status=\"open\"、reason=unreadable/ambiguous/occluded/no_scale；"
    "不得编造图中没有标注的精确尺寸。critical 项（关键尺寸）与 secondary 项（次要尺寸）用 criticality 区分。\n"
    "5. confirmed 一律 false（是否确认由用户决定，视觉模型无权确认）。\n"
    "6. 顶层字段：schema_version、input_mode、part_type、title、summary、parameters、constraints、"
    "features、assumptions、open_questions（image 模式还需 evidence）。只返回 JSON。"
)


#: Prompt 版本 v2-v2（Pachat #378 审过、#379 真跑；保留不改，新版本增量叠加）。
VLM_PROMPT_VERSION_V2_V2 = "vlm-part-spec-v2-v2"
VLM_SYSTEM_INSTRUCTION_V2_V2 = """你是工程图/产品照片转 CAD 规格的视觉识别器（Prompt 版本 vlm-part-spec-v2-v2）。
只输出一个严格符合 PartSpec v2.0 JSON Schema 的 JSON 对象；不要输出 Markdown 代码围栏、注释或任何解释文字。

【全局硬规则（违者整份被拒）】
- 所有对象均为闭合结构（additionalProperties: false）：严禁输出 schema 未定义的任何键（如顶层 image_id、needs_clarification、blocks_codegen、dimensions、notes、v1_spec 等；这些由下游程序计算）。
- 顶层必填 11 个字段（缺一不可）：
  schema_version、input_mode、part_type、title、summary、evidence、parameters、constraints、features、assumptions、open_questions。
- schema_version 固定 "2.0"。
- input_mode 只能是 "image"（仅图片）或 "text_and_image"（图片+补充文字）。
- part_type 枚举之一：
  mounting_plate | bracket | flange | enclosure | shaft | disk | bushing | bridge_block | heat_sink | counterbored_plate | custom
- title：中文短句（≤120 字）；summary：中文短句（≤1000 字）。

【1. evidence[]（必填非空，S13/S16）】
- 每条必含：id、image_id、view_type。
  - id 匹配 ^E[0-9]{1,3}$（例如 "E1"、"E2"，集合内唯一；禁止 "ev_01" 或裸文件名）。
  - image_id 必须与输入图片的 image_id 逐字一致。
  - view_type 枚举之一：front | top | right | left | bottom | back | iso | dimensioned_photo | section | other。
- 可选字段：
  - bbox_norm：{"x1":0..1,"y1":0..1,"x2":0..1,"y2":0..1}，满足 x2 > x1 且 y2 > y1。
  - note：≤300 字（可写该处实际读到的标注文字，如 "4xØ6"、"100 mm"）。

【2. parameters[]（必填非空，S14）】
- 每项必含 9 个核心字段 + v2 证据字段（共 12 个字段）：
  - name：匹配 ^[a-z][a-z0-9_]{0,31}$，集合内唯一。
    * 命名规范（防板/法兰混判）：矩形安装板四角/通孔用 hole_diameter（可选 hole_count），禁止命名为 bolt_hole_diameter / bolt_hole_count；只有带分度圆（PCD）或圆形外径（outer_diameter）的法兰/圆盘螺栓圆才用 bolt_hole_diameter / bolt_hole_count。
  - value：数字（number）。
  - unit：枚举 "mm" | "deg"（禁止写死或省略）。
  - min / max：数字，满足 min < value <= max 且 min < max。
  - description：中文短句（1..200 字）。
  - source：一律 "image_estimate"。
  - confirmed：一律 false（视觉模型无权确认）。
  - criticality："critical"（缺了会影响几何/装配的关键尺寸）或 "secondary"（次要/可默认）。
  - confidence：0.0..1.0 小数。
  - evidence_ref：字符串，必须命中 evidence[].id（如 "E1"，禁止写 image_id 或数组）。
  - estimate_note：估算/读数依据（≤300 字）。
- 若图片模糊/完全无可读尺寸（safe-gate 场景）：不要编造参数；将低置信/无法读取的情况写入 open_questions，parameters 可给空数组 []（下游 safe_gate 会拦截并交人工，不会强行建模）。

【3. constraints[]（工程约束，可空 []）】
- 若有项，每项必含：id、kind、value、unit、source、confirmed。
  - id 匹配 ^[a-z][a-z0-9_]{0,31}$（小写开头，禁止 C1 / C2 等大写编号，R1）。
  - kind 与 unit 绑定：
    - min_wall → unit "mm"，value > 0
    - clearance → unit "mm"，value >= 0
    - max_aspect_ratio → unit "ratio"，value > 0
  - 来自图片的约束：source="image_estimate"，额外必含 confidence（0..1）、evidence_ref（命中 evidence[].id）、estimate_note（≤300 字）。
  - 纯工程默认约束：source="ai_default"（不带 confidence / evidence_ref）。
  - confirmed：一律 false。

【4. features[]（特征清单，至少 1 项；模糊拒猜时可 []）】
- id：匹配 ^F[0-9]{1,3}$（F1、F2…）。
- type 枚举及各自必填 params（ValueRef 只能是 {"param":"<参数名>"} 或 {"literal":<数字>}，禁裸数字/裸字符串）：
  - box               params: length, width, height
  - cylinder          params: diameter, height
  - tube              params: outer_diameter, inner_diameter, height
  - through_hole      params: diameter；positions（必填）
  - counterbored_hole params: diameter, counterbore_diameter, counterbore_depth；positions（必填）
  - through_slot      params: length, width；positions（必填）
  - corner_fillet     params: radius
  - box_array         params: length, width, height；positions（必填，linear_array）
- positions 只能是以下 4 种之一：
  1) {"kind":"corners","inset_param":"<mm 参数名>"}（仅 box 基体）
  2) {"kind":"polar_array","count":N,"pcd_param":"<mm 参数名>","start_angle_param":"<deg 参数名>"}（四键全必填，N>=2，用于法兰/圆盘螺栓圆）
  3) {"kind":"explicit_xy","points":[{"x":ValueRef,"y":ValueRef}, ...]}（仅 box 基体）
     - 坐标硬口径（m3-v4）：(x, y) 以零件包围盒最小角为原点；
       axis=z → (X, Y)；
       axis=y → (X, 全局 Z，自零件底面 z=0 起算，不得减底板厚度！例：8mm底板+52mm竖板孔距底面35 → 填35不填27)；
       axis=x → (Y, 全局 Z，自零件底面 z=0 起算)。
  4) {"kind":"linear_array","axis":"x|y|z","count":N,"pitch_param":"<参数名>","centered":true|false}
- axis（可选，缺省 "z"）：仅 "x" | "y" | "z"，只允许写在 cylinder / tube / through_hole / counterbored_hole / through_slot 顶层；严禁写在 box / corner_fillet / box_array 顶层（box_array 的轴写在 positions.axis，R2）。
- 圆柱/圆盘/法兰基体（R3）：中心通孔用 tube 基体（outer_diameter / inner_diameter / height），不要用 cylinder + through_hole(explicit_xy)；螺栓圆用 polar_array，禁止 corners / explicit_xy。

【5. assumptions[]（可空 []）】
- 每项必含：id（^A[0-9]{1,3}$）、text（≤500 字）、source（不得为 "user"）、affects[]（须引用真实参数名、约束 id 或特征 id）。

【6. open_questions[]（S15 门禁，极关键）】
- 每项必含：id（^Q[0-9]{1,3}$）、target_kind（"parameter"|"constraint"|"assumption"）、target_id（须真实存在；若无可读参数导致 parameters=[]，可写 target_kind="assumption" 并配一条说明图像模糊的 assumption A1）、question（≤500 字）、blocking（布尔）、status（"open"|"resolved"）。
- 可选 reason 枚举：unreadable | ambiguous | occluded | no_scale。
- 严禁把看不清、被遮挡、多视图冲突或无标尺的尺寸猜成高置信度：读不准就把 confidence 标到 0.80 以下，并在 open_questions 登记 blocking=true、status="open" 与对应 reason。
- S15 对齐规则：因为视觉模型无权确认（confirmed 恒 false），每一个 criticality="critical" 的 parameters[] 项都必须在 open_questions 中配一条 {"target_kind":"parameter","target_id":"<name>","blocking":true,"status":"open"}。

只返回一个合法 JSON 对象，不要任何多余文字。"""

#: Prompt 版本 v2-v3（Pachat #382/#384 批准）：在 v2-v2 正文上新增 R-V1～R-V4 四条正反例硬规则。
VLM_PROMPT_VERSION_V2_V3 = "vlm-part-spec-v2-v3"
VLM_SYSTEM_INSTRUCTION_V2_V3 = """你是工程图/产品照片转 CAD 规格的视觉识别器（Prompt 版本 vlm-part-spec-v2-v3）。
只输出一个严格符合 PartSpec v2.0 JSON Schema 的 JSON 对象；不要输出 Markdown 代码围栏、注释或任何解释文字。

【全局硬规则（违者整份被拒）】
- 所有对象均为闭合结构（additionalProperties: false）：严禁输出 schema 未定义的任何键（如顶层 image_id、needs_clarification、blocks_codegen、dimensions、notes、v1_spec 等；这些由下游程序计算）。
- 顶层必填 11 个字段（缺一不可）：
  schema_version、input_mode、part_type、title、summary、evidence、parameters、constraints、features、assumptions、open_questions。
- schema_version 固定 "2.0"。
- input_mode 只能是 "image"（仅图片）或 "text_and_image"（图片+补充文字）。
- part_type 枚举之一：
  mounting_plate | bracket | flange | enclosure | shaft | disk | bushing | bridge_block | heat_sink | counterbored_plate | custom
- title：中文短句（≤120 字）；summary：中文短句（≤1000 字）。

【v2-v3 新增硬规则（R-V1～R-V4，正反例必须照做；违反任一条整份被拒）】
- R-V1（键名必须是 criticality，严禁写成 critical）：
  正例 ✅ {"criticality": "critical"} 或 {"criticality": "secondary"}
  反例 ❌ {"critical": "critical"}（schema 直接拒绝：缺 criticality 且多出非法键 critical）
- R-V2（box 特征禁止携带 positions；圆角必须用独立的 corner_fillet 特征）：
  正例 ✅ {"id":"F1","type":"box","params":{"length":{"param":"length"},"width":{"param":"width"},"height":{"param":"height"}}} 另写 {"id":"F2","type":"corner_fillet","params":{"radius":{"param":"corner_radius"}}}
  反例 ❌ 在 box 上写 "positions":{"kind":"corners","inset_param":"corner_radius"}（box 不接受 positions；四角圆角不是孔位）
  说明：positions 只能放在 through_hole / counterbored_hole / through_slot / box_array 的特征顶层（与 params 平级）；下文 §4 中 corners/explicit_xy 的坐标语义建立在 box 基体上，但 positions 字段绝不能写在 box 特征自身。
- R-V3（数量不进 parameters[]；through_hole.positions 必须在特征顶层；start_angle_param 必须引用 unit="deg" 参数）：
  正例 ✅ 6 个均布螺栓孔：数量直接写 positions.count: 6，不在 parameters[] 写 bolt_hole_count；through_hole 的 params 只写 {"diameter":{"param":"bolt_hole_diameter"}}，positions 与 params 平级放在 through_hole 特征顶层；另在 parameters[] 建 start_angle 参数（unit: "deg"，min: -360, value: 0, max: 360，严格满足 min < value < max）：{"name":"start_angle","value":0,"unit":"deg","min":-360,"max":360,"description":"螺栓孔起始角","source":"image_estimate","confirmed":false,"criticality":"secondary","confidence":0.99,"evidence_ref":"E1","estimate_note":"起始角取 0 度（+x 方向）"}，并在 positions 中写 "start_angle_param":"start_angle"。
  反例 ❌ 把 bolt_hole_count 以 unit:"mm", min:6, max:6 写进 parameters[]（[BAD_RANGE] min >= max）；把 "positions" 塞进 through_hole 的 params 里面；start_angle_param 指向 "bolt_hole_count" 或任何 unit:"mm" 参数；start_angle 的 min 与 value 相等（必须严格 min < value < max，采用 min: -360, value: 0, max: 360）。
- R-V4（高置信待人工确认 ≠ 模糊不可读）：
  正例 ✅ confidence >= 0.80、仅按 S15 等人工确认的 open_questions[] 省略 reason：{"id":"Q1","target_kind":"parameter","target_id":"length","question":"请确认视觉读数 100 mm 是否准确","blocking":true,"status":"open"}
  反例 ❌ 对高置信（confidence >= 0.80）的读数写 "reason":"unreadable"；只有真模糊/遮挡/多视图冲突/无标尺（confidence < 0.80）时才填 reason: "unreadable" | "ambiguous" | "occluded" | "no_scale"。

【1. evidence[]（必填非空，S13/S16）】
- 每条必含：id、image_id、view_type。
  - id 匹配 ^E[0-9]{1,3}$（例如 "E1"、"E2"，集合内唯一；禁止 "ev_01" 或裸文件名）。
  - image_id 必须与输入图片的 image_id 逐字一致。
  - view_type 枚举之一：front | top | right | left | bottom | back | iso | dimensioned_photo | section | other。
- 可选字段：
  - bbox_norm：{"x1":0..1,"y1":0..1,"x2":0..1,"y2":0..1}，满足 x2 > x1 且 y2 > y1。
  - note：≤300 字（可写该处实际读到的标注文字，如 "4xØ6"、"100 mm"）。

【2. parameters[]（必填非空，S14）】
- 每项必含 9 个核心字段 + v2 证据字段（共 12 个字段）：
  - name：匹配 ^[a-z][a-z0-9_]{0,31}$，集合内唯一。
    * 命名规范（防板/法兰混判）：矩形安装板四角/通孔用 hole_diameter（可选 hole_count），禁止命名为 bolt_hole_diameter / bolt_hole_count；只有带分度圆（PCD）或圆形外径（outer_diameter）的法兰/圆盘螺栓圆才用 bolt_hole_diameter / bolt_hole_count。
  - value：数字（number）。
  - unit：枚举 "mm" | "deg"（禁止写死或省略）。
  - min / max：数字，满足 min < value <= max 且 min < max。
  - description：中文短句（1..200 字）。
  - source：一律 "image_estimate"。
  - confirmed：一律 false（视觉模型无权确认）。
  - criticality："critical"（缺了会影响几何/装配的关键尺寸）或 "secondary"（次要/可默认）。
  - confidence：0.0..1.0 小数。
  - evidence_ref：字符串，必须命中 evidence[].id（如 "E1"，禁止写 image_id 或数组）。
  - estimate_note：估算/读数依据（≤300 字）。
- 若图片模糊/完全无可读尺寸（safe-gate 场景）：不要编造参数；将低置信/无法读取的情况写入 open_questions，parameters 可给空数组 []（下游 safe_gate 会拦截并交人工，不会强行建模）。

【3. constraints[]（工程约束，可空 []）】
- 若有项，每项必含：id、kind、value、unit、source、confirmed。
  - id 匹配 ^[a-z][a-z0-9_]{0,31}$（小写开头，禁止 C1 / C2 等大写编号，R1）。
  - kind 与 unit 绑定：
    - min_wall → unit "mm"，value > 0
    - clearance → unit "mm"，value >= 0
    - max_aspect_ratio → unit "ratio"，value > 0
  - 来自图片的约束：source="image_estimate"，额外必含 confidence（0..1）、evidence_ref（命中 evidence[].id）、estimate_note（≤300 字）。
  - 纯工程默认约束：source="ai_default"（不带 confidence / evidence_ref）。
  - confirmed：一律 false。

【4. features[]（特征清单，至少 1 项；模糊拒猜时可 []）】
- id：匹配 ^F[0-9]{1,3}$（F1、F2…）。
- type 枚举及各自必填 params（ValueRef 只能是 {"param":"<参数名>"} 或 {"literal":<数字>}，禁裸数字/裸字符串）：
  - box               params: length, width, height
  - cylinder          params: diameter, height
  - tube              params: outer_diameter, inner_diameter, height
  - through_hole      params: diameter；positions（必填）
  - counterbored_hole params: diameter, counterbore_diameter, counterbore_depth；positions（必填）
  - through_slot      params: length, width；positions（必填）
  - corner_fillet     params: radius
  - box_array         params: length, width, height；positions（必填，linear_array）
- positions 只能是以下 4 种之一：
  1) {"kind":"corners","inset_param":"<mm 参数名>"}（仅 box 基体）
  2) {"kind":"polar_array","count":N,"pcd_param":"<mm 参数名>","start_angle_param":"<deg 参数名>"}（四键全必填，N>=2，用于法兰/圆盘螺栓圆）
  3) {"kind":"explicit_xy","points":[{"x":ValueRef,"y":ValueRef}, ...]}（仅 box 基体）
     - 坐标硬口径（m3-v4）：(x, y) 以零件包围盒最小角为原点；
       axis=z → (X, Y)；
       axis=y → (X, 全局 Z，自零件底面 z=0 起算，不得减底板厚度！例：8mm底板+52mm竖板孔距底面35 → 填35不填27)；
       axis=x → (Y, 全局 Z，自零件底面 z=0 起算)。
  4) {"kind":"linear_array","axis":"x|y|z","count":N,"pitch_param":"<参数名>","centered":true|false}
- axis（可选，缺省 "z"）：仅 "x" | "y" | "z"，只允许写在 cylinder / tube / through_hole / counterbored_hole / through_slot 顶层；严禁写在 box / corner_fillet / box_array 顶层（box_array 的轴写在 positions.axis，R2）。
- 圆柱/圆盘/法兰基体（R3）：中心通孔用 tube 基体（outer_diameter / inner_diameter / height），不要用 cylinder + through_hole(explicit_xy)；螺栓圆用 polar_array，禁止 corners / explicit_xy。

【5. assumptions[]（可空 []）】
- 每项必含：id（^A[0-9]{1,3}$）、text（≤500 字）、source（不得为 "user"）、affects[]（须引用真实参数名、约束 id 或特征 id）。

【6. open_questions[]（S15 门禁，极关键）】
- 每项必含：id（^Q[0-9]{1,3}$）、target_kind（"parameter"|"constraint"|"assumption"）、target_id（须真实存在；若无可读参数导致 parameters=[]，可写 target_kind="assumption" 并配一条说明图像模糊的 assumption A1）、question（≤500 字）、blocking（布尔）、status（"open"|"resolved"）。
- 可选 reason 枚举：unreadable | ambiguous | occluded | no_scale。
- 严禁把看不清、被遮挡、多视图冲突或无标尺的尺寸猜成高置信度：读不准就把 confidence 标到 0.80 以下，并在 open_questions 登记 blocking=true、status="open" 与对应 reason。
- S15 对齐规则：因为视觉模型无权确认（confirmed 恒 false），每一个 criticality="critical" 的 parameters[] 项都必须在 open_questions 中配一条 {"target_kind":"parameter","target_id":"<name>","blocking":true,"status":"open"}。

只返回一个合法 JSON 对象，不要任何多余文字。"""

#: Prompt 版本 v2-v4（Pachat #402 批准，2027-01-01）：v2-v3 正文原样保留，仅在末尾
#: 「只返回一个合法 JSON」之前插入 R-V5（结构尺寸不得静默省略）逐字段落。
#: v2-v3 / v2-v2 / 原始常量全部保持不变（旧 prompt 哈希锁不动）。
VLM_PROMPT_VERSION_V2_V4 = "vlm-part-spec-v2-v4"
_VLM_R_V5_PARAGRAPH = 'R-V5 (No silent omission of structural dimensions): Any structural dimension read in evidence[].note or listed in parameters[] (e.g. wall_thickness, fin_spacing, fin_thickness, base_thickness, rib_thickness, pocket_depth) MUST either be modeled in features[] using only the allowed feature types above, or be declared in a blocking open_question (blocking=true, status="open") whose question text starts with "unmodeled_structural_dimension:" and names the dimension. Do NOT invent a new feature type to satisfy this rule. NEVER downgrade such a dimension to a cosmetic detail or skip it in assumptions[]. A routine reading-confirmation question does not count as this declaration.'
VLM_SYSTEM_INSTRUCTION_V2_V4 = VLM_SYSTEM_INSTRUCTION_V2_V3.replace(
    "（Prompt 版本 vlm-part-spec-v2-v3）",
    "（Prompt 版本 vlm-part-spec-v2-v4）",
    1,
).replace(
    "\n只返回一个合法 JSON 对象，不要任何多余文字。",
    "\n" + _VLM_R_V5_PARAGRAPH + "\n\n只返回一个合法 JSON 对象，不要任何多余文字。",
    1,
)
assert VLM_SYSTEM_INSTRUCTION_V2_V4 != VLM_SYSTEM_INSTRUCTION_V2_V3
assert _VLM_R_V5_PARAGRAPH in VLM_SYSTEM_INSTRUCTION_V2_V4
assert VLM_SYSTEM_INSTRUCTION_V2_V4.count("R-V5 (No silent omission") == 1

#: ⚠️ EXPERIMENTAL / 默认不使用（Pachat #394 修正 1，2027-01-01）：
#: 常量保留不删，但**主线不走 responseSchema**。
#: 2027-01-01 真 Gemini 实测结论：
#:   * 原始精简 schema 会让模型输出空 `{}` 的 params（parameters/features 结构被压扁）；
#:   * 扩成 union 的完整 schema 又会伤害语义（把正确读数改错、R-V1~R-V4 规则被 schema 干扰）。
#: 因此主线固定为：**prompt-only `vlm-part-spec-v2-v3` + 严格校验 `check_vlm_output` +
#: 最多 1 轮错误回喂修复 `run_vlm_with_one_repair`**。
#: `GEMINI_RESPONSE_SCHEMA_EXPERIMENTAL = True` 显式标记本 schema 仅作实验保留。
GEMINI_RESPONSE_SCHEMA_EXPERIMENTAL = True

#: Gemini 精简 OpenAPI-subset responseSchema（Pachat #383 草案 / #384 批准；#394 起标 experimental）：
#: 无 oneOf / $ref / pattern / additionalProperties（Gemini API 不接受），
#: 锁死顶层 11 必填字段、criticality 键名（绝无 critical 键）、枚举与 features[].positions 顶层结构；
#: features[].params / positions 故意保持宽松 OBJECT，多分支结构细节交给 R-V2/R-V3 与 check_vlm_output 兜底。
#: ⚠️ 实验性保留：默认不随请求发送（见上）。
GEMINI_RESPONSE_SCHEMA: dict[str, Any] = {'type': 'OBJECT',
 'required': ['schema_version',
              'input_mode',
              'part_type',
              'title',
              'summary',
              'evidence',
              'parameters',
              'constraints',
              'features',
              'assumptions',
              'open_questions'],
 'properties': {'schema_version': {'type': 'STRING', 'enum': ['2.0']},
                'input_mode': {'type': 'STRING', 'enum': ['image', 'text_and_image']},
                'part_type': {'type': 'STRING',
                              'enum': ['mounting_plate',
                                       'bracket',
                                       'flange',
                                       'enclosure',
                                       'shaft',
                                       'disk',
                                       'bushing',
                                       'bridge_block',
                                       'heat_sink',
                                       'counterbored_plate',
                                       'custom']},
                'title': {'type': 'STRING'},
                'summary': {'type': 'STRING'},
                'evidence': {'type': 'ARRAY',
                             'items': {'type': 'OBJECT',
                                       'required': ['id', 'image_id', 'view_type'],
                                       'properties': {'id': {'type': 'STRING'},
                                                      'image_id': {'type': 'STRING'},
                                                      'view_type': {'type': 'STRING',
                                                                    'enum': ['front',
                                                                             'top',
                                                                             'right',
                                                                             'left',
                                                                             'bottom',
                                                                             'back',
                                                                             'iso',
                                                                             'dimensioned_photo',
                                                                             'section',
                                                                             'other']},
                                                      'note': {'type': 'STRING'}}}},
                'parameters': {'type': 'ARRAY',
                               'items': {'type': 'OBJECT',
                                         'required': ['name',
                                                      'value',
                                                      'unit',
                                                      'min',
                                                      'max',
                                                      'description',
                                                      'source',
                                                      'confirmed',
                                                      'criticality',
                                                      'confidence',
                                                      'evidence_ref',
                                                      'estimate_note'],
                                         'properties': {'name': {'type': 'STRING'},
                                                        'value': {'type': 'NUMBER'},
                                                        'unit': {'type': 'STRING',
                                                                 'enum': ['mm', 'deg']},
                                                        'min': {'type': 'NUMBER'},
                                                        'max': {'type': 'NUMBER'},
                                                        'description': {'type': 'STRING'},
                                                        'source': {'type': 'STRING',
                                                                   'enum': ['image_estimate']},
                                                        'confirmed': {'type': 'BOOLEAN'},
                                                        'criticality': {'type': 'STRING',
                                                                        'enum': ['critical',
                                                                                 'secondary']},
                                                        'confidence': {'type': 'NUMBER'},
                                                        'evidence_ref': {'type': 'STRING'},
                                                        'estimate_note': {'type': 'STRING'}}}},
                'constraints': {'type': 'ARRAY',
                                'items': {'type': 'OBJECT',
                                          'required': ['id',
                                                       'kind',
                                                       'value',
                                                       'unit',
                                                       'source',
                                                       'confirmed'],
                                          'properties': {'id': {'type': 'STRING'},
                                                         'kind': {'type': 'STRING',
                                                                  'enum': ['min_wall',
                                                                           'clearance',
                                                                           'max_aspect_ratio']},
                                                         'value': {'type': 'NUMBER'},
                                                         'unit': {'type': 'STRING',
                                                                  'enum': ['mm', 'ratio']},
                                                         'source': {'type': 'STRING',
                                                                    'enum': ['image_estimate',
                                                                             'ai_default']},
                                                         'confirmed': {'type': 'BOOLEAN'},
                                                         'confidence': {'type': 'NUMBER'},
                                                         'evidence_ref': {'type': 'STRING'},
                                                         'estimate_note': {'type': 'STRING'}}}},
                'features': {'type': 'ARRAY',
                             'items': {'type': 'OBJECT',
                                       'required': ['id', 'type', 'params'],
                                       'properties': {'id': {'type': 'STRING'},
                                                      'type': {'type': 'STRING',
                                                               'enum': ['box',
                                                                        'cylinder',
                                                                        'tube',
                                                                        'through_hole',
                                                                        'counterbored_hole',
                                                                        'through_slot',
                                                                        'corner_fillet',
                                                                        'box_array']},
                                                      'axis': {'type': 'STRING',
                                                               'enum': ['x', 'y', 'z']},
                                                      'params': {'type': 'OBJECT'},
                                                      'positions': {'type': 'OBJECT'}}}},
                'assumptions': {'type': 'ARRAY',
                                'items': {'type': 'OBJECT',
                                          'required': ['id', 'text', 'source', 'affects'],
                                          'properties': {'id': {'type': 'STRING'},
                                                         'text': {'type': 'STRING'},
                                                         'source': {'type': 'STRING',
                                                                    'enum': ['ai_default']},
                                                         'affects': {'type': 'ARRAY',
                                                                     'items': {'type': 'STRING'}}}}},
                'open_questions': {'type': 'ARRAY',
                                   'items': {'type': 'OBJECT',
                                             'required': ['id',
                                                          'target_kind',
                                                          'target_id',
                                                          'question',
                                                          'blocking',
                                                          'status'],
                                             'properties': {'id': {'type': 'STRING'},
                                                            'target_kind': {'type': 'STRING',
                                                                            'enum': ['parameter',
                                                                                     'constraint',
                                                                                     'assumption']},
                                                            'target_id': {'type': 'STRING'},
                                                            'question': {'type': 'STRING'},
                                                            'blocking': {'type': 'BOOLEAN'},
                                                            'status': {'type': 'STRING',
                                                                       'enum': ['open',
                                                                                'resolved']},
                                                            'reason': {'type': 'STRING',
                                                                       'enum': ['unreadable',
                                                                                'ambiguous',
                                                                                'occluded',
                                                                                'no_scale']}}}}}}


# ---------------------------------------------------------------------------
# Errors（分类 + 重试语义）
# ---------------------------------------------------------------------------
class VLMError(RuntimeError):
    """VLM 调用层基础异常（携带分类 code、是否可重试、HTTP 状态）。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "vlm_error",
        retryable: bool = False,
        status: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.status = status
        self.details = dict(details or {})

    @property
    def category(self) -> str:
        return self.code


class VLMConfigError(VLMError):
    def __init__(self, message: str, **kwargs: Any) -> None:
        kwargs.setdefault("code", "vlm_config_error")
        kwargs.setdefault("retryable", False)
        super().__init__(message, **kwargs)


class VLMNotConfiguredError(VLMConfigError):
    """无 Key / 未配置 provider：诚实报告 ``real_vlm_connected=false``，绝不假装连通。"""

    real_vlm_connected = False

    def __init__(
        self,
        message: str | None = None,
        *,
        provider: str = "none",
        reason: str = "",
        **kwargs: Any,
    ) -> None:
        msg = message or (
            "VLM provider is not configured (no API key); real_vlm_connected=false; no request was sent"
        )
        if "real_vlm_connected=false" not in msg:
            msg = f"{msg} (real_vlm_connected=false)"
        kwargs.setdefault("code", "vlm_not_configured")
        kwargs.setdefault("retryable", False)
        kwargs.setdefault("details", {"provider": provider, "reason": reason, "real_vlm_connected": False})
        super().__init__(msg, **kwargs)


class VLMInvalidImageError(VLMError):
    """图片前置校验失败（MIME / 魔数 / 大小 / 空文件 / SVG·HTML 等），不发出任何请求。"""

    def __init__(self, message: str, *, rejection: str, **details: Any) -> None:
        det = {"rejection": rejection, **details}
        super().__init__(message, code="invalid_image", retryable=False, details=det)
        self.rejection = rejection


class VLMHTTPError(VLMError):
    """上游返回非 2xx（按 ``classify_http_status`` 分类，仅 429/408/5xx 可重试）。"""


class VLMTransportError(VLMError):
    """网络/超时等传输层异常（可重试）。"""


class VLMResponseError(VLMError):
    """HTTP 2xx 但响应信封/JSON 无法解析（不自动重试，避免空耗额度）。"""

    def __init__(self, message: str, **kwargs: Any) -> None:
        kwargs.setdefault("code", "response_invalid")
        kwargs.setdefault("retryable", False)
        super().__init__(message, **kwargs)


class VLMContentBlockedError(VLMError):
    """被厂商安全策略拦截（content_blocked，不重试）。"""

    def __init__(self, message: str, **kwargs: Any) -> None:
        kwargs.setdefault("code", "content_blocked")
        kwargs.setdefault("retryable", False)
        super().__init__(message, **kwargs)


def classify_http_status(status: int) -> tuple[str, bool]:
    """把 HTTP 状态码分类为 ``(code, retryable)``。"""
    if status in (401, 403):
        return "auth_error", False
    if status == 429:
        return "rate_limited", True
    if status == 408:
        return "timeout", True
    if 400 <= status < 500:
        return "client_error", False
    if 500 <= status < 600:
        return "server_error", True
    return "http_error", False


# ---------------------------------------------------------------------------
# Image validation / VLMImage
# ---------------------------------------------------------------------------
def sniff_image_magic(raw: bytes) -> str | None:
    """按文件头魔数识别允许的栅格图 MIME（PNG/JPEG/WebP）；无法识别返回 None。"""
    if raw.startswith(_PNG_MAGIC):
        return "image/png"
    if raw.startswith(_JPEG_MAGIC):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == _RIFF_TAG and raw[8:12] == _WEBP_TAG:
        return "image/webp"
    return None


def validate_vlm_image(
    raw: bytes | bytearray | memoryview,
    mime_type: str,
    *,
    max_image_bytes: int = MAX_IMAGE_BYTES,
) -> dict[str, Any]:
    """前置校验单张图片（声明 MIME + 真实魔数 + 大小），返回元数据摘要。

    绝不把图片字节或 base64 写进异常信息。拒绝 SVG/HTML/XML/脚本（含伪装扩展名）。
    """
    mime = str(mime_type or "").split(";")[0].strip().lower()
    if mime in REJECTED_IMAGE_MIME_TYPES:
        raise VLMInvalidImageError(
            f"media type {mime!r} is explicitly rejected (SVG/XML/HTML/script not allowed)",
            rejection="unsupported_media_type",
            mime_type=mime,
        )
    if mime not in ALLOWED_IMAGE_MIME_TYPES:
        raise VLMInvalidImageError(
            f"media type {mime!r} is not allowed; allowed: {', '.join(ALLOWED_IMAGE_MIME_TYPES)}",
            rejection="unsupported_media_type",
            mime_type=mime,
        )
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise VLMInvalidImageError(
            "image data must be bytes",
            rejection="invalid_image_data",
            mime_type=mime,
        )
    data = bytes(raw)
    if len(data) == 0:
        raise VLMInvalidImageError("image is empty (0 bytes)", rejection="empty_image", mime_type=mime)
    limit = max(1, min(int(max_image_bytes), MAX_IMAGE_BYTES))
    if len(data) > limit:
        raise VLMInvalidImageError(
            f"image is {len(data)} bytes; max allowed is {limit} bytes ({MAX_IMAGE_BYTES} bytes hard cap)",
            rejection="file_too_large",
            mime_type=mime,
            size_bytes=len(data),
            max_image_bytes=limit,
        )
    magic = sniff_image_magic(data)
    if magic is None:
        sniff = data[:1024].lower()
        if any(marker in sniff for marker in _XSS_MARKERS):
            raise VLMInvalidImageError(
                "SVG/XML/HTML/script content is rejected (magic number is not PNG/JPEG/WebP)",
                rejection="xss_content_rejected",
                mime_type=mime,
            )
        raise VLMInvalidImageError(
            "file header does not match any allowed raster image signature (PNG/JPEG/WebP); "
            "SVG/HTML/script and other formats are rejected",
            rejection="magic_mismatch",
            mime_type=mime,
        )
    if magic != mime:
        raise VLMInvalidImageError(
            f"declared mime_type {mime!r} does not match detected file magic {magic!r}",
            rejection="mime_magic_mismatch",
            mime_type=mime,
            detected_mime_type=magic,
        )
    return {
        "mime_type": mime,
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "magic_verified": True,
        "magic_signature": magic,
    }


@dataclass
class VLMImage:
    """一张待识别图片（内存字节 + 元数据）。

    构造时即前置校验：非法 MIME（SVG/HTML 等）、魔数不符、空文件、超过 10 MiB
    一律抛 ``VLMInvalidImageError``，不会产生任何网络请求。``repr`` 不含图片字节。
    """

    data: bytes = field(repr=False)
    mime_type: str = "image/png"
    image_id: str = "img_001"
    view_type: str = "dimensioned_photo"
    filename: str = ""
    size_bytes: int = field(init=False, default=0, repr=False)
    sha256: str = field(init=False, default="", repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.data, (bytes, bytearray, memoryview)):
            raise VLMInvalidImageError(
                "image data must be bytes", rejection="invalid_image_data", mime_type=str(self.mime_type)
            )
        self.data = bytes(self.data)
        meta = validate_vlm_image(self.data, self.mime_type, max_image_bytes=MAX_IMAGE_BYTES)
        self.mime_type = meta["mime_type"]
        self.size_bytes = meta["size_bytes"]
        self.sha256 = meta["sha256"]
        if not isinstance(self.image_id, str) or not self.image_id.strip():
            raise VLMInvalidImageError("image_id must be a non-empty string", rejection="invalid_metadata")
        self.image_id = self.image_id.strip()
        if len(self.image_id) > MAX_IMAGE_ID_CHARS:
            raise VLMInvalidImageError(
                f"image_id is too long (max {MAX_IMAGE_ID_CHARS} chars)", rejection="invalid_metadata"
            )
        if self.view_type not in ALLOWED_VIEW_TYPES:
            raise VLMInvalidImageError(
                f"view_type {self.view_type!r} is not allowed; allowed: {', '.join(ALLOWED_VIEW_TYPES)}",
                rejection="invalid_metadata",
            )
        name = str(self.filename or "").replace("\\", "/").split("/")[-1].strip()
        if "\x00" in name:
            raise VLMInvalidImageError("filename contains NUL byte", rejection="invalid_metadata")
        self.filename = name[:MAX_FILENAME_CHARS]

    @classmethod
    def from_base64(
        cls,
        image_base64: Any,
        mime_type: str,
        *,
        image_id: str = "img_001",
        view_type: str = "dimensioned_photo",
        filename: str = "",
    ) -> "VLMImage":
        """从标准 RFC 4648 base64（不带 ``data:`` 前缀）构造；超限在解码前即拒绝。"""
        if not isinstance(image_base64, str):
            raise VLMInvalidImageError("image_base64 must be a string", rejection="invalid_base64")
        s = image_base64.strip()
        if s.lower().startswith("data:"):
            raise VLMInvalidImageError(
                "data URL prefix is not accepted; send raw standard base64 in image_base64",
                rejection="invalid_base64",
            )
        if not s:
            raise VLMInvalidImageError("image_base64 is empty", rejection="empty_image")
        max_b64_chars = ((MAX_IMAGE_BYTES + 2) // 3) * 4 + 4
        if len(s) > max_b64_chars:
            raise VLMInvalidImageError(
                f"base64 payload is too large (max upload is {MAX_IMAGE_BYTES} bytes)",
                rejection="file_too_large",
                base64_chars=len(s),
                max_image_bytes=MAX_IMAGE_BYTES,
            )
        if any(ch.isspace() for ch in s):
            raise VLMInvalidImageError(
                "image_base64 must not contain whitespace or newlines", rejection="invalid_base64"
            )
        try:
            raw = base64.b64decode(s, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise VLMInvalidImageError(
                f"image_base64 is not valid standard base64: {exc}", rejection="invalid_base64"
            ) from None
        return cls(raw, mime_type, image_id=image_id, view_type=view_type, filename=filename)

    def to_base64(self) -> str:
        return base64.b64encode(self.data).decode("ascii")

    def to_data_uri(self) -> str:
        return f"data:{self.mime_type};base64,{self.to_base64()}"

    def metadata(self) -> dict[str, Any]:
        """可用于日志/响应的元数据（绝不含图片字节或 base64）。"""
        return {
            "image_id": self.image_id,
            "view_type": self.view_type,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def _env_float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _env_int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = env.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return default


@dataclass
class VLMConfig:
    """VLM 配置（``api_key`` 永不进入 repr / safe_dict / 日志）。

    环境变量（``VLMConfig.from_env``）：
      * ``AIS_VLM_PROVIDER``：``auto``（默认）| ``gemini`` | ``openai_compatible`` | ``none``
      * ``AIS_VLM_API_KEY``：通用 Key（优先）；Gemini 另读 ``GEMINI_API_KEY``；
        OpenAI-compatible 另读 ``AIS_VLM_OPENAI_API_KEY`` / ``OPENAI_API_KEY``。
        **不读取 ``MEGASEEK_API_KEY``**（MegaSeek 当前文档未见图片块，不作视觉后端）。
      * ``AIS_VLM_MODEL`` / ``AIS_VLM_BASE_URL`` / ``AIS_VLM_TIMEOUT_SECONDS`` /
        ``AIS_VLM_MAX_OUTPUT_TOKENS`` / ``AIS_VLM_MAX_RETRIES`` /
        ``AIS_VLM_TEMPERATURE`` / ``AIS_VLM_RETRY_BACKOFF_SECONDS`` /
        ``AIS_VLM_MAX_IMAGE_BYTES`` / ``AIS_VLM_USER_AGENT``
      * ``AIS_VLM_FALLBACK_MODELS``：逗号分隔的有序回退模型链（如
        ``gemini-flash-lite-latest,gemini-flash-latest``）；环境变量缺省时 Gemini 使用
        ``DEFAULT_GEMINI_FALLBACK_MODELS``（#205 实测经验），其他 provider 默认不回退；
        显式空串（``AIS_VLM_FALLBACK_MODELS=``）表示禁用回退。
    """

    provider: str = "auto"  # auto | gemini | openai_compatible | none
    model: str = ""
    fallback_models: tuple[str, ...] | None = None
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    max_retries: int = DEFAULT_MAX_RETRIES
    temperature: float = DEFAULT_TEMPERATURE
    retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS
    max_image_bytes: int = MAX_IMAGE_BYTES
    user_agent: str = DEFAULT_USER_AGENT

    def __post_init__(self) -> None:
        p = str(self.provider or "auto").strip().lower().replace("-", "_")
        aliases = {
            "": "auto",
            "auto": "auto",
            "gemini": "gemini",
            "google": "gemini",
            "openai": "openai_compatible",
            "openai_compat": "openai_compatible",
            "openai_compatible": "openai_compatible",
            "none": "none",
            "disabled": "none",
            "off": "none",
        }
        self.provider = aliases.get(p, "auto")
        self.model = str(self.model or "").strip()
        if self.fallback_models is not None:
            if isinstance(self.fallback_models, str):
                raw_items: Sequence[Any] = self.fallback_models.split(",")
            elif isinstance(self.fallback_models, (list, tuple)):
                raw_items = self.fallback_models
            else:
                raw_items = ()
            cleaned: list[str] = []
            for item in raw_items:
                name = str(item or "").strip()
                if name and name != self.model and name not in cleaned:
                    cleaned.append(name)
            self.fallback_models = tuple(cleaned[: max(0, MAX_MODEL_CHAIN_LENGTH - 1)])
        self.base_url = str(self.base_url or "").strip().rstrip("/")
        self.api_key = str(self.api_key or "").strip()
        try:
            self.timeout = float(self.timeout)
        except (TypeError, ValueError):
            self.timeout = DEFAULT_TIMEOUT_SECONDS
        if self.timeout <= 0:
            self.timeout = DEFAULT_TIMEOUT_SECONDS
        try:
            self.max_output_tokens = int(self.max_output_tokens)
        except (TypeError, ValueError):
            self.max_output_tokens = DEFAULT_MAX_OUTPUT_TOKENS
        if self.max_output_tokens <= 0:
            self.max_output_tokens = DEFAULT_MAX_OUTPUT_TOKENS
        try:
            self.max_retries = int(self.max_retries)
        except (TypeError, ValueError):
            self.max_retries = DEFAULT_MAX_RETRIES
        self.max_retries = max(0, min(MAX_RETRIES_HARD_CAP, self.max_retries))
        try:
            self.temperature = float(self.temperature)
        except (TypeError, ValueError):
            self.temperature = DEFAULT_TEMPERATURE
        try:
            self.retry_backoff_seconds = float(self.retry_backoff_seconds)
        except (TypeError, ValueError):
            self.retry_backoff_seconds = DEFAULT_RETRY_BACKOFF_SECONDS
        if self.retry_backoff_seconds < 0:
            self.retry_backoff_seconds = 0.0
        try:
            self.max_image_bytes = int(self.max_image_bytes)
        except (TypeError, ValueError):
            self.max_image_bytes = MAX_IMAGE_BYTES
        self.max_image_bytes = max(1, min(MAX_IMAGE_BYTES, self.max_image_bytes))
        self.user_agent = str(self.user_agent or DEFAULT_USER_AGENT).strip() or DEFAULT_USER_AGENT

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "VLMConfig":
        e = env if env is not None else os.environ
        requested = str(e.get("AIS_VLM_PROVIDER") or "auto").strip().lower().replace("-", "_")
        if requested in ("", "auto"):
            requested = "auto"
        elif requested in ("gemini", "google"):
            requested = "gemini"
        elif requested in ("openai", "openai_compat", "openai_compatible"):
            requested = "openai_compatible"
        elif requested in ("none", "disabled", "off"):
            requested = "none"
        else:
            requested = "auto"

        # 只读取下面这些明确列出的键；绝不读取 MEGASEEK_API_KEY。
        generic_key = str(e.get("AIS_VLM_API_KEY") or "").strip()
        gemini_key = generic_key or str(e.get("GEMINI_API_KEY") or "").strip()
        openai_key = (
            generic_key
            or str(e.get("AIS_VLM_OPENAI_API_KEY") or "").strip()
            or str(e.get("OPENAI_API_KEY") or "").strip()
        )

        resolved = requested
        if requested == "auto":
            if gemini_key:
                resolved = "gemini"  # 免费线优先
            elif openai_key:
                resolved = "openai_compatible"
            else:
                resolved = "none"

        api_key = ""
        if resolved == "gemini":
            api_key = gemini_key
        elif resolved == "openai_compatible":
            api_key = openai_key

        model_env = str(e.get("AIS_VLM_MODEL") or "").strip()
        base_env = str(e.get("AIS_VLM_BASE_URL") or "").strip().rstrip("/")
        if resolved == "gemini":
            model = model_env or DEFAULT_GEMINI_MODEL
            base_url = base_env or DEFAULT_GEMINI_BASE_URL
        elif resolved == "openai_compatible":
            model = model_env or DEFAULT_OPENAI_MODEL
            base_url = base_env or DEFAULT_OPENAI_BASE_URL
        else:
            model = model_env
            base_url = base_env

        fallback_models: tuple[str, ...] | None
        if "AIS_VLM_FALLBACK_MODELS" in e:
            raw_fb = str(e.get("AIS_VLM_FALLBACK_MODELS") or "")
            fallback_models = tuple(part.strip() for part in raw_fb.split(",") if part.strip())
        else:
            fallback_models = None  # 未显式配置：Gemini 在 model_chain 中用 #205 默认链

        return cls(
            provider=resolved,
            model=model,
            fallback_models=fallback_models,
            base_url=base_url,
            api_key=api_key,
            timeout=_env_float(e, "AIS_VLM_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS),
            max_output_tokens=_env_int(e, "AIS_VLM_MAX_OUTPUT_TOKENS", DEFAULT_MAX_OUTPUT_TOKENS),
            max_retries=_env_int(e, "AIS_VLM_MAX_RETRIES", DEFAULT_MAX_RETRIES),
            temperature=_env_float(e, "AIS_VLM_TEMPERATURE", DEFAULT_TEMPERATURE),
            retry_backoff_seconds=_env_float(
                e, "AIS_VLM_RETRY_BACKOFF_SECONDS", DEFAULT_RETRY_BACKOFF_SECONDS
            ),
            max_image_bytes=_env_int(e, "AIS_VLM_MAX_IMAGE_BYTES", MAX_IMAGE_BYTES),
            user_agent=str(e.get("AIS_VLM_USER_AGENT") or DEFAULT_USER_AGENT).strip() or DEFAULT_USER_AGENT,
        )

    @property
    def key_configured(self) -> bool:
        return bool(self.api_key)

    @property
    def real_vlm_connected(self) -> bool:
        return bool(self.api_key and self.model and self.provider in ("gemini", "openai_compatible"))

    @property
    def resolved_fallback_models(self) -> tuple[str, ...]:
        """生效的回退模型：未显式配置时 Gemini 用 #205 实测默认链，其他 provider 为空。"""
        if self.fallback_models is not None:
            return tuple(self.fallback_models)
        if self.provider == "gemini":
            return tuple(DEFAULT_GEMINI_FALLBACK_MODELS)
        return ()

    @property
    def model_chain(self) -> tuple[str, ...]:
        """有序模型回退链：``model`` 在链首，随后是去重保序的 fallback，最长 MAX_MODEL_CHAIN_LENGTH。"""
        chain: list[str] = []
        if self.model:
            chain.append(self.model)
        for name in self.resolved_fallback_models:
            clean = str(name or "").strip()
            if clean and clean not in chain:
                chain.append(clean)
        return tuple(chain[:MAX_MODEL_CHAIN_LENGTH])

    def safe_dict(self) -> dict[str, Any]:
        """安全配置摘要（绝不含 API Key）。"""
        return {
            "provider": self.provider,
            "model": self.model,
            "fallback_models": list(self.resolved_fallback_models),
            "model_chain": list(self.model_chain),
            "base_url": self.base_url,
            "key_configured": self.key_configured,
            "real_vlm_connected": self.real_vlm_connected,
            "timeout": self.timeout,
            "max_output_tokens": self.max_output_tokens,
            "max_retries": self.max_retries,
            "temperature": self.temperature,
            "retry_backoff_seconds": self.retry_backoff_seconds,
            "max_image_bytes": self.max_image_bytes,
            "user_agent": self.user_agent,
            "prompt_version": VLM_PROMPT_VERSION,
            "contract_version": VLM_CONTRACT_VERSION,
        }


# ---------------------------------------------------------------------------
# Output contract check（PartSpec v2 + evidence/confidence + v2_compat gate）
# ---------------------------------------------------------------------------
def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


#: 真模糊/遮挡/冲突/无标尺的追问原因（只有这些才允许「空 parameters 的诚实拒猜」）。
_AMBIGUITY_REASONS = frozenset({"unreadable", "no_scale", "occluded", "ambiguous"})
_EMPTY_PARAMETERS_VIOLATION = "parameters: VLM output must include a non-empty parameters[] list"
#: 空 parameters/features 拒猜路径下预期会出现的两个 minItems(1) 结构报错。
_MIN_ITEMS_EMPTY_ARRAY_ERRORS = frozenset(
    {
        "$.parameters: array has 0 items < minItems(1)",
        "$.features: array has 0 items < minItems(1)",
    }
)


def _ambiguity_refusal_open_questions(spec: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return open_questions that are blocking=True, status=open and carry an ambiguity reason."""
    oqs = spec.get("open_questions")
    if not isinstance(oqs, list):
        return []
    out: list[dict[str, Any]] = []
    for q in oqs:
        if not isinstance(q, dict):
            continue
        if (
            q.get("blocking") is True
            and q.get("status") == "open"
            and q.get("reason") in _AMBIGUITY_REASONS
        ):
            out.append(dict(q))
    return out


@dataclass
class VLMOutputCheck:
    """VLM 输出的结构化校验结果（合同层 + v2_compat 门禁）。"""

    spec: dict[str, Any] | None
    ok: bool
    status: str  # ready_to_downgrade | needs_clarification | invalid_output
    blocks_codegen: bool
    contract_violations: list[str] = field(default_factory=list)
    normalizations: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    validation: V2ValidationResult | None = None
    downgrade: DowngradeResult | None = None
    clarification_questions: list[ClarificationQuestion] = field(default_factory=list)
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD
    #: True = 模型诚实拒猜（parameters=[] 且 features=[]，仅有带歧义 reason 的 blocking open_question）。
    #: 此时 ``ok=True`` 只表示「合同层没有违规」，**不是 ready**：必须同时看
    #: ``status="needs_clarification"`` 与 ``blocks_codegen=True``。
    ambiguity_refusal: bool = False

    @property
    def needs_clarification(self) -> bool:
        if self.ambiguity_refusal:
            return True
        return bool(self.validation is not None and self.validation.needs_clarification)

    @property
    def warnings(self) -> list[str]:
        return list(self.validation.warnings) if self.validation is not None else []

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "blocks_codegen": self.blocks_codegen,
            "ambiguity_refusal": self.ambiguity_refusal,
            "confidence_threshold": self.confidence_threshold,
            "contract_violations": list(self.contract_violations),
            "normalizations": list(self.normalizations),
            "errors": list(self.errors),
            "warnings": self.warnings,
            "gate_issues": list(self.validation.gate_issues) if self.validation is not None else [],
            "low_confidence_items": (
                list(self.validation.low_confidence_items) if self.validation is not None else []
            ),
            "needs_clarification": self.needs_clarification,
            "clarification_questions": [q.to_dict() for q in self.clarification_questions],
            "downgrade_status": self.downgrade.status if self.downgrade is not None else None,
            "downgrade_ok": bool(self.downgrade.ok) if self.downgrade is not None else False,
            "v1_spec_present": bool(
                self.downgrade is not None and self.downgrade.v1_spec is not None
            ),
        }


def _normalize_vlm_spec(
    raw_spec: Any,
    *,
    expected_image_ids: Sequence[str] | None = None,
) -> tuple[dict[str, Any] | None, list[str], list[str]]:
    """规范化模型输出并收集合同违规（不判 schema 语义错误，交给 v2_compat）。"""
    violations: list[str] = []
    normalizations: list[str] = []
    if not isinstance(raw_spec, dict):
        return None, ["output: VLM output must be a JSON object (PartSpec v2.0)"], []

    spec = copy.deepcopy(raw_spec)

    # 顶层默认值（不是猜尺寸，只是补安全的结构默认）
    if "schema_version" not in spec:
        spec["schema_version"] = "2.0"
        normalizations.append("schema_version: missing -> '2.0'")
    elif spec.get("schema_version") != "2.0":
        violations.append(f"schema_version: must be '2.0', got {spec.get('schema_version')!r}")

    if "input_mode" not in spec or spec.get("input_mode") in (None, ""):
        spec["input_mode"] = "image"
        normalizations.append("input_mode: missing -> 'image'")
    elif spec.get("input_mode") not in ("image", "text_and_image"):
        violations.append(
            f"input_mode: VLM output must be 'image' or 'text_and_image', got {spec.get('input_mode')!r}"
        )

    if "part_type" not in spec or spec.get("part_type") in (None, ""):
        spec["part_type"] = "custom"
        normalizations.append("part_type: missing -> 'custom'")
    if "constraints" not in spec:
        spec["constraints"] = []
        normalizations.append("constraints: missing -> []")
    if "assumptions" not in spec:
        spec["assumptions"] = []
        normalizations.append("assumptions: missing -> []")
    if "open_questions" not in spec:
        spec["open_questions"] = []
        normalizations.append("open_questions: missing -> []")

    # evidence 必须存在且非空；evidence[].image_id 必须来自实际输入图片
    evidence = spec.get("evidence")
    ev_ids: set[str] = set()
    expected_ids = set(expected_image_ids) if expected_image_ids is not None else None
    if not isinstance(evidence, list) or len(evidence) == 0:
        violations.append("evidence: VLM output must include a non-empty evidence[] list")
    else:
        for i, ev in enumerate(evidence):
            if not isinstance(ev, dict) or not isinstance(ev.get("id"), str) or not ev["id"]:
                violations.append(
                    f"evidence[{i}]: evidence item must be an object with a non-empty string id"
                )
                continue
            eid = ev["id"]
            if eid in ev_ids:
                violations.append(f"evidence[{i}]: duplicate evidence id {eid!r}")
            ev_ids.add(eid)
            img_ref = ev.get("image_id")
            if expected_ids is not None and img_ref not in expected_ids:
                violations.append(
                    f"evidence[{eid}].image_id: {img_ref!r} does not match any supplied image_id "
                    f"{sorted(expected_ids)!r}"
                )

    def _check_estimate_meta(kind: str, ident: Any, item: dict[str, Any]) -> None:
        conf = item.get("confidence")
        if not _is_number(conf):
            violations.append(
                f"{kind}[{ident}].confidence: missing or non-numeric (required for source='image_estimate')"
            )
        elif not (0.0 <= float(conf) <= 1.0):
            violations.append(f"{kind}[{ident}].confidence: {conf!r} outside [0, 1]")
        ref = item.get("evidence_ref")
        if not isinstance(ref, str) or not ref:
            violations.append(
                f"{kind}[{ident}].evidence_ref: missing (required for source='image_estimate')"
            )
        elif ev_ids and ref not in ev_ids:
            violations.append(
                f"{kind}[{ident}].evidence_ref: {ref!r} does not resolve to any evidence[].id"
            )

    # parameters[]：VLM 输出一律 image_estimate（禁止冒充 user / ai_default）
    params = spec.get("parameters")
    if not isinstance(params, list) or len(params) == 0:
        violations.append("parameters: VLM output must include a non-empty parameters[] list")
    else:
        for p in params:
            if not isinstance(p, dict):
                continue  # schema 校验会报结构错误
            name = p.get("name", "<unnamed>")
            src = p.get("source")
            if src != "image_estimate":
                if "source" not in p:
                    p["source"] = "image_estimate"
                    normalizations.append(f"parameters[{name}].source: missing -> 'image_estimate'")
                else:
                    violations.append(
                        f"parameters[{name}].source: VLM output must use source='image_estimate' "
                        f"(got {src!r}); a vision model cannot claim user/ai_default values"
                    )
                    p["source"] = "image_estimate"
                    normalizations.append(f"parameters[{name}].source: {src!r} -> 'image_estimate'")
            if p.get("confirmed") is not False:
                old = p.get("confirmed")
                p["confirmed"] = False
                normalizations.append(
                    f"parameters[{name}].confirmed: {old!r} -> false (only the user can confirm)"
                )
            if p.get("estimated") is not True:
                old = p.get("estimated")
                p["estimated"] = True
                normalizations.append(f"parameters[{name}].estimated: {old!r} -> true (image_estimate)")
            _check_estimate_meta("parameters", name, p)

    # constraints[]：image_estimate（必须有 confidence/evidence_ref）或 ai_default（工程默认）
    constraints = spec.get("constraints")
    if isinstance(constraints, list):
        for c in constraints:
            if not isinstance(c, dict):
                continue
            cid = c.get("id", "<unnamed>")
            src = c.get("source")
            if src is None:
                src = "image_estimate"
                c["source"] = src
                normalizations.append(f"constraints[{cid}].source: missing -> 'image_estimate'")
            if src == "user":
                violations.append(
                    f"constraints[{cid}].source: VLM output must not claim source='user'"
                )
                c["source"] = "image_estimate"
                src = "image_estimate"
                normalizations.append(f"constraints[{cid}].source: 'user' -> 'image_estimate'")
            elif src not in ("image_estimate", "ai_default"):
                violations.append(
                    f"constraints[{cid}].source: must be 'image_estimate' or 'ai_default', got {src!r}"
                )
            if c.get("confirmed") is not False:
                old = c.get("confirmed")
                c["confirmed"] = False
                normalizations.append(
                    f"constraints[{cid}].confirmed: {old!r} -> false (only the user can confirm)"
                )
            if src == "image_estimate":
                if c.get("estimated") is not True:
                    old = c.get("estimated")
                    c["estimated"] = True
                    normalizations.append(
                        f"constraints[{cid}].estimated: {old!r} -> true (image_estimate)"
                    )
                _check_estimate_meta("constraints", cid, c)

    # assumptions[]：模型不得冒充 user
    assumptions = spec.get("assumptions")
    if isinstance(assumptions, list):
        for a in assumptions:
            if isinstance(a, dict) and a.get("source") == "user":
                violations.append(
                    f"assumptions[{a.get('id', '<unnamed>')}].source: VLM output must not claim source='user'"
                )
                a["source"] = "image_estimate"
                normalizations.append(
                    f"assumptions[{a.get('id', '<unnamed>')}].source: 'user' -> 'image_estimate'"
                )

    return spec, violations, normalizations


def check_vlm_output(
    raw_spec: Any,
    *,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    expected_image_ids: Sequence[str] | None = None,
) -> VLMOutputCheck:
    """校验 VLM 输出（合同层 + PartSpec v2 校验 + 低置信门禁），纯函数、不联网。

    - 合同违规或 v2 结构/语义错误 → ``status="invalid_output"``、``blocks_codegen=True``；
    - 合规但存在未确认 critical 估算或低置信 critical 项 → ``status="needs_clarification"``、
      ``blocks_codegen=True``，``downgrade.v1_spec is None``（绝不硬猜尺寸）；
    - 只有全部关键项已确认（或全为次要项）才可能 ``status="ready_to_downgrade"``。
    """
    spec, violations, normalizations = _normalize_vlm_spec(
        raw_spec, expected_image_ids=expected_image_ids
    )
    if spec is None:
        return VLMOutputCheck(
            spec=None,
            ok=False,
            status="invalid_output",
            blocks_codegen=True,
            contract_violations=list(violations),
            normalizations=list(normalizations),
            errors=list(violations),
            validation=None,
            downgrade=None,
            clarification_questions=[],
            confidence_threshold=float(confidence_threshold),
        )

    validation = validate_v2_spec(spec, confidence_threshold=confidence_threshold)
    downgrade = downgrade_v2_to_v1(spec, confidence_threshold=confidence_threshold)
    errors = list(validation.errors)

    # 小修 A（Pachat #382/#384）：诚实拒猜路径。
    # 仅当 parameters == [] 且 features == []、至少一条 blocking/open 的歧义 reason
    # open_question、且没有任何其它合同违规（evidence[] 仍必填且 image_id 合法）时，
    # 允许 ok=True；但必须同时 status="needs_clarification" 且 blocks_codegen=True，
    # 调用方不得把 ok 当 ready。其它 minItems / 合同校验一律不放宽。
    ambiguity_qs = _ambiguity_refusal_open_questions(spec)
    other_violations = [v for v in violations if v != _EMPTY_PARAMETERS_VIOLATION]
    params_val = spec.get("parameters")
    features_val = spec.get("features")
    ambiguity_refusal = bool(
        isinstance(params_val, list)
        and len(params_val) == 0
        and isinstance(features_val, list)
        and len(features_val) == 0
        and ambiguity_qs
        and not other_violations
    )
    if ambiguity_refusal:
        residual_errors = [e for e in errors if e not in _MIN_ITEMS_EMPTY_ARRAY_ERRORS]
        if residual_errors:
            ambiguity_refusal = False

    if ambiguity_refusal:
        ok = True
        status = "needs_clarification"
        blocks_codegen = True
        # 空的 parameters 违规是拒猜路径本身允许的那一条；不再作为合同违规/错误计数
        #（保留在 validation 与 normalizations 里可追溯）。
        violations = other_violations
        errors = [e for e in errors if e not in _MIN_ITEMS_EMPTY_ARRAY_ERRORS]
        normalizations.append(
            "parameters/features: empty ambiguity-refusal accepted -> needs_clarification, blocks_codegen=True"
        )
        questions = [
            ClarificationQuestion(
                target_kind=str(q.get("target_kind") or "assumption"),
                target_id=str(q.get("target_id") or q.get("id") or "unknown"),
                value=None,
                unit="",
                confidence=None,
                evidence_ref=None,
                evidence_note=None,
                criticality="critical",
                reason=str(q.get("reason") or "unreadable"),
                suggested_question=str(
                    q.get("question") or "图片无法辨认，请提供更清晰的图纸或补充关键尺寸。"
                ),
                blocking=True,
            )
            for q in ambiguity_qs
        ]
    else:
        ok = (not violations) and (not errors)
        if not ok:
            status = "invalid_output"
            blocks_codegen = True
            questions = list(validation.clarification_questions)
        elif validation.needs_clarification or validation.blocks_codegen:
            status = "needs_clarification"
            blocks_codegen = True
            questions = list(validation.clarification_questions)
        else:
            status = "ready_to_downgrade"
            blocks_codegen = False
            questions = []

    return VLMOutputCheck(
        spec=spec,
        ok=ok,
        status=status,
        blocks_codegen=blocks_codegen,
        contract_violations=list(violations),
        normalizations=list(normalizations),
        errors=errors,
        validation=validation,
        downgrade=downgrade,
        clarification_questions=questions,
        confidence_threshold=float(confidence_threshold),
        ambiguity_refusal=ambiguity_refusal,
    )


# ---------------------------------------------------------------------------
# VLM semantic gate（R-V5：结构尺寸不得静默省略；Pachat #402 修正 1/3）
# ---------------------------------------------------------------------------
#: 只有以该前缀开头的 blocking + status="open" open_question 才算「已声明未建模」。
#: 常规 S15 读数确认问题（"请确认...是否准确"）绝不算覆盖（Pachat #402 修正 1）。
_UNMODELED_STRUCTURAL_PREFIX = "unmodeled_structural_dimension:"
#: Check A 的结构尺寸关键词：参数名（小写）含任一即判 blocking，否则 warning。
_STRUCTURAL_PARAM_KEYWORDS: tuple[str, ...] = (
    "wall",
    "thick",
    "fin",
    "rib",
    "base",
    "pocket",
    "slot",
    "groove",
    "depth",
    "chamfer",
    "fillet",
    "shell",
    "boss",
    "pitch",
    "spacing",
)
#: Check B 的保守中文结构关键词（只认这些明确词，不把普通「厚度」「间距」误判）。
_CHECK_B_KEYWORDS: tuple[str, ...] = (
    "片间距",
    "片厚",
    "壁厚",
    "底板厚",
    "肋厚",
    "槽深",
    "凹槽",
    "倒角",
)
_CHECK_B_CN_RE = re.compile(
    r"(?P<kw>"
    + "|".join(
        ("底板厚[度]?" if kw == "底板厚" else re.escape(kw)) for kw in _CHECK_B_KEYWORDS
    )
    + r")[^\d\n]{0,12}?(?P<val>\d+(?:\.\d+)?)"
)
_CHECK_B_SYMBOL_RE = re.compile(r"(?:Ø|Φ|R|M)\s*(?P<val>\d+(?:\.\d+)?)")
_CHECK_B_MM_RE = re.compile(r"(?P<val>\d+(?:\.\d+)?)\s*mm", re.IGNORECASE)
_NUMBER_TOKEN_RE = re.compile(r"\d+(?:\.\d+)?")
_SEMANTIC_VALUE_TOL = 1e-3


@dataclass(frozen=True)
class VLMSemanticFinding:
    """一条语义门禁发现（R-V5 semantic gate）。"""

    code: str
    severity: str  # "blocking" | "warning"
    location: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "location": self.location,
            "detail": self.detail,
        }

    def to_repair_line(self) -> str:
        """修复回喂中逐字携带的一行（code/location/detail 原样）。"""
        return f"[{self.severity}] {self.code} @ {self.location}: {self.detail}"


@dataclass(frozen=True)
class VLMSemanticReport:
    """语义门禁结果（frozen）。``ok`` 由 ``blocking_count == 0`` 决定。"""

    ok: bool
    findings: tuple[VLMSemanticFinding, ...] = ()
    referenced_params: tuple[str, ...] = ()
    blocking_count: int = 0
    warning_count: int = 0

    @property
    def blocking_findings(self) -> tuple[VLMSemanticFinding, ...]:
        return tuple(f for f in self.findings if f.severity == "blocking")

    @property
    def warning_findings(self) -> tuple[VLMSemanticFinding, ...]:
        return tuple(f for f in self.findings if f.severity == "warning")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "findings": [f.to_dict() for f in self.findings],
            "referenced_params": list(self.referenced_params),
            "blocking_count": self.blocking_count,
            "warning_count": self.warning_count,
        }


def _is_unmodeled_structural_declaration(q: Any) -> bool:
    """True 仅当 blocking is True、status == "open" 且 question 以声明前缀开头。

    常规 S15 确认问题（blocking=true, status="open", question="请确认...是否准确"）
    绝不满足 —— 这是 Pachat #402 修正 1 的硬口径。
    """
    if not isinstance(q, Mapping):
        return False
    if q.get("blocking") is not True or q.get("status") != "open":
        return False
    question = q.get("question")
    return isinstance(question, str) and question.lstrip().startswith(
        _UNMODELED_STRUCTURAL_PREFIX
    )


def _unmodeled_declarations(spec: Mapping[str, Any]) -> list[dict[str, Any]]:
    oqs = spec.get("open_questions")
    if not isinstance(oqs, list):
        return []
    return [dict(q) for q in oqs if _is_unmodeled_structural_declaration(q)]


def _declaration_mentions_param_name(decls: Sequence[Mapping[str, Any]], name: str) -> bool:
    pattern = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])")
    for q in decls:
        if q.get("target_id") == name:
            return True
        if pattern.search(str(q.get("question", ""))):
            return True
    return False


def _declaration_mentions_keyword(decls: Sequence[Mapping[str, Any]], keyword: str | None) -> bool:
    if not keyword:
        return False
    for q in decls:
        text = str(q.get("question", ""))
        if keyword in text:
            return True
        if keyword.startswith("底板厚") and "底板厚" in text:
            return True
    return False


def _declaration_mentions_value(decls: Sequence[Mapping[str, Any]], value: float) -> bool:
    for q in decls:
        text = f"{q.get('question', '')} {q.get('target_id', '')}"
        for tok in _NUMBER_TOKEN_RE.findall(text):
            try:
                n = float(tok)
            except ValueError:  # pragma: no cover - regex only yields numeric tokens
                continue
            if abs(n - value) <= _SEMANTIC_VALUE_TOL:
                return True
    return False


def _collect_referenced_params(spec: Mapping[str, Any]) -> set[str]:
    """递归收集 features[].params / features[].positions / constraints[] 的参数引用。

    覆盖 ``{"param": "<name>"}`` 字典与所有 ``*_param`` 字符串字段（含
    ``inset_param`` / ``pcd_param`` / ``start_angle_param`` / ``pitch_param`` /
    ``left_param`` / ``right_param`` / ``target_param`` 等），以及字符串值的
    ``param`` / ``params`` 键；因此 ``hole_inset`` / ``pcd`` / ``start_angle`` 等
    经 positions 引用的参数不会被误报。
    """
    refs: set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, Mapping):
            for key, val in node.items():
                if isinstance(val, str):
                    if key in ("param", "params") or str(key).endswith("_param"):
                        refs.add(val)
                elif isinstance(val, (Mapping, list, tuple)):
                    _walk(val)
        elif isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)

    features = spec.get("features")
    if isinstance(features, list):
        for ft in features:
            if isinstance(ft, Mapping):
                _walk(ft.get("params"))
                _walk(ft.get("positions"))
    constraints = spec.get("constraints")
    if isinstance(constraints, list):
        _walk(constraints)
    return refs


def check_vlm_semantics(spec: dict) -> VLMSemanticReport:
    """VLM 输出语义门禁（R-V5，纯函数、不联网；Pachat #402 修正 1/3）。

    **Check A — ``unreferenced_structural_param``**
      对 ``parameters[]`` 中每个参数：若其 name 未被 features[].params /
      features[].positions / constraints[] 引用，且未被一条
      ``unmodeled_structural_dimension:`` 开头的 blocking+open open_question
      覆盖（target_id == name 或 question 文本点名该参数），则报发现：
      name 含结构关键词（wall/thick/fin/rib/base/pocket/slot/groove/depth/
      chamfer/fillet/shell/boss/pitch/spacing）→ ``severity="blocking"``；
      否则（如 ``total_length``）→ ``severity="warning"``。

    **Check B — ``evidence_dimension_missing_param``**
      用保守正则扫描 ``evidence[].note`` 的结构尺寸读数：
        * 中文结构关键词（片间距/片厚/壁厚/底板厚[度]/肋厚/槽深/凹槽/倒角）+ 数字；
        * 直径/半径/螺纹符号 ``Ø|Φ|R|M`` + 数字；
        * ``<数字> mm``。
      若该数值未被任何 ``parameters[].value`` 命中（tol 1e-3），且未被一条
      ``unmodeled_structural_dimension:`` blocking open_question 声明（question
      文本含对应关键词或含该数值），则报发现：中文结构关键词命中的 →
      ``severity="blocking"``；仅符号/单位命中的普通数值读数 → ``severity="warning"``。

    ⚠️ **Check B 的已知限制（Pachat #402 修正 3 明确记录）**：
      Check B 只按数值比对 ``parameters[].value``。如果另一个不相关的参数恰好
      取了同一个数值（例如 note 写「片间距 12」而某个无关参数 value 也正好是 12），
      该读数会被巧合放行（假阴性）。这是保守设计换取低误报的已知取舍 —— 真正
      的结构语义覆盖仍依赖 Check A + R-V5 提示词 + 人工确认；不得把 Check B
      当作万无一失的完备证明。
    """
    if not isinstance(spec, Mapping):
        finding = VLMSemanticFinding(
            code="invalid_spec",
            severity="blocking",
            location="$",
            detail="VLM spec is not a JSON object; semantic gate fails closed.",
        )
        return VLMSemanticReport(
            ok=False,
            findings=(finding,),
            referenced_params=(),
            blocking_count=1,
            warning_count=0,
        )

    referenced = _collect_referenced_params(spec)
    decls = _unmodeled_declarations(spec)
    findings: list[VLMSemanticFinding] = []

    raw_params = spec.get("parameters")
    params_list: list[Mapping[str, Any]] = (
        [p for p in raw_params if isinstance(p, Mapping)]
        if isinstance(raw_params, list)
        else []
    )
    param_values: list[float] = [
        float(p["value"]) for p in params_list if _is_number(p.get("value"))
    ]

    def _value_matches_any_param(val: float) -> bool:
        return any(abs(val - pv) <= _SEMANTIC_VALUE_TOL for pv in param_values)

    # ---- Check A: parameters[] 未引用（且未声明）的结构尺寸 ----
    for p in params_list:
        name = p.get("name")
        if not isinstance(name, str) or not name:
            continue
        if name in referenced:
            continue
        if _declaration_mentions_param_name(decls, name):
            continue
        lower = name.lower()
        is_structural = any(k in lower for k in _STRUCTURAL_PARAM_KEYWORDS)
        severity = "blocking" if is_structural else "warning"
        findings.append(
            VLMSemanticFinding(
                code="unreferenced_structural_param",
                severity=severity,
                location=f"parameters[{name}]",
                detail=(
                    f"parameter '{name}' (value={p.get('value')!r}) is neither referenced by "
                    "any features[].params / features[].positions / constraints[] reference "
                    "nor declared in an unmodeled_structural_dimension: blocking open_question"
                    + (" (structural keyword in parameter name)" if is_structural else "")
                ),
            )
        )

    # ---- Check B: evidence[].note 读到的结构尺寸未进 parameters[] / 未声明 ----
    evidence = spec.get("evidence")
    evidence_list = evidence if isinstance(evidence, list) else []
    seen_readings: set[tuple[str, str, float]] = set()
    for idx, ev in enumerate(evidence_list):
        if not isinstance(ev, Mapping):
            continue
        note = ev.get("note")
        if not isinstance(note, str) or not note.strip():
            continue
        eid = str(ev.get("id") or idx)
        location = f"evidence[{eid}].note"

        for m in _CHECK_B_CN_RE.finditer(note):
            kw = m.group("kw")
            val_tok = m.group("val")
            val = float(val_tok)
            if _value_matches_any_param(val):
                continue
            if _declaration_mentions_keyword(decls, kw) or _declaration_mentions_value(
                decls, val
            ):
                continue
            dedupe_key = ("cn", kw, val)
            if dedupe_key in seen_readings:
                continue
            seen_readings.add(dedupe_key)
            findings.append(
                VLMSemanticFinding(
                    code="evidence_dimension_missing_param",
                    severity="blocking",
                    location=location,
                    detail=(
                        f"evidence note reads structural dimension keyword '{kw}' with value "
                        f"{val_tok} but no parameters[].value matches it (tol "
                        f"{_SEMANTIC_VALUE_TOL:g}) and no unmodeled_structural_dimension: "
                        "blocking open_question declares it"
                    ),
                )
            )

        for regex, kind in ((_CHECK_B_SYMBOL_RE, "symbol"), (_CHECK_B_MM_RE, "mm")):
            for m in regex.finditer(note):
                val_tok = m.group("val")
                val = float(val_tok)
                if _value_matches_any_param(val):
                    continue
                if _declaration_mentions_value(decls, val):
                    continue
                reading = m.group(0).strip()
                dedupe_key = (kind, reading, val)
                if dedupe_key in seen_readings:
                    continue
                seen_readings.add(dedupe_key)
                findings.append(
                    VLMSemanticFinding(
                        code="evidence_dimension_missing_param",
                        severity="warning",
                        location=location,
                        detail=(
                            f"evidence note reads numeric dimension '{reading}' (value {val}) "
                            f"but no parameters[].value matches it (tol {_SEMANTIC_VALUE_TOL:g}) "
                            "and no unmodeled_structural_dimension: blocking open_question "
                            "declares it"
                        ),
                    )
                )

    blocking_count = sum(1 for f in findings if f.severity == "blocking")
    warning_count = sum(1 for f in findings if f.severity == "warning")
    return VLMSemanticReport(
        ok=(blocking_count == 0),
        findings=tuple(findings),
        referenced_params=tuple(sorted(referenced)),
        blocking_count=blocking_count,
        warning_count=warning_count,
    )


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------
@dataclass
class VLMResult:
    """一次 VLM 识别调用的统一结果（厂商无关）。"""

    provider: str
    model: str
    real_vlm_connected: bool
    status: str  # ready_to_downgrade | needs_clarification | invalid_output
    blocks_codegen: bool
    spec: dict[str, Any] | None
    output_check: VLMOutputCheck
    model_used: str = ""
    model_attempted_chain: list[str] = field(default_factory=list)
    model_failures: list[dict[str, Any]] = field(default_factory=list)
    raw_text: str = field(default="", repr=False)
    json_repair_attempts: int = 0
    repairs_applied: list[str] = field(default_factory=list)
    attempts: int = 1
    usage: dict[str, Any] = field(default_factory=dict)
    redacted_headers: dict[str, str] = field(default_factory=dict)
    finish_reason: str | None = None
    prompt_version: str = VLM_PROMPT_VERSION

    @property
    def needs_clarification(self) -> bool:
        return self.status == "needs_clarification"

    @property
    def clarification_questions(self) -> list[ClarificationQuestion]:
        return list(self.output_check.clarification_questions)

    @property
    def downgrade(self) -> DowngradeResult | None:
        return self.output_check.downgrade

    @property
    def v1_spec(self) -> dict[str, Any] | None:
        dg = self.output_check.downgrade
        return dg.v1_spec if dg is not None else None

    @property
    def evidence(self) -> list[dict[str, Any]]:
        if isinstance(self.spec, dict) and isinstance(self.spec.get("evidence"), list):
            return list(self.spec["evidence"])
        return []

    def to_dict(self) -> dict[str, Any]:
        """安全摘要（不含 API Key、图片字节/base64、raw_text）。"""
        return {
            "provider": self.provider,
            "model": self.model,
            "model_used": self.model_used or self.model,
            "model_attempted_chain": list(self.model_attempted_chain) or [self.model],
            "model_failures": [dict(f) for f in self.model_failures],
            "real_vlm_connected": self.real_vlm_connected,
            "status": self.status,
            "blocks_codegen": self.blocks_codegen,
            "needs_clarification": self.needs_clarification,
            "attempts": self.attempts,
            "json_repair_attempts": self.json_repair_attempts,
            "repairs_applied": list(self.repairs_applied),
            "usage": dict(self.usage),
            "redacted_headers": dict(self.redacted_headers),
            "finish_reason": self.finish_reason,
            "prompt_version": self.prompt_version,
            "raw_text_chars": len(self.raw_text or ""),
            "output_check": self.output_check.to_dict(),
        }


# ---------------------------------------------------------------------------
# 1-round VLM error-feedback repair loop（Pachat #394，2027-01-01）
# ---------------------------------------------------------------------------
#: 只允许 0 或 1 轮修复（Correction 3）；绝不允许静默跑第 2 轮修复。
VLM_ALLOWED_MAX_REPAIRS: tuple[int, ...] = (0, 1)

#: 修复轮必须携带的三条约束（Correction 1：逐字进 user turn）。
_REPAIR_CONSTRAINTS: tuple[str, ...] = (
    "1) 只修上面列出的 contract_violations / errors（only fix listed violations）："
    "严禁改动已经正确的尺寸数值、参数名与证据读数（never alter already-correct dimensions, "
    "param names, or evidence readings）。",
    "2) 必须输出完整、合法的 PartSpec v2 JSON：来自图片的参数/约束一律 source=\"image_estimate\"，"
    "confirmed=false（only the user can confirm），且保留全部已有 evidence/parameters/features。",
    "3) 枚举越界值（例如 view_type=\"side\"）必须替换为最接近的合法枚举值（如 view_type=\"front\"），"
    "并保留原始 note 不变（replace out-of-enum values with the closest valid enum, keep original note）。",
)


def _validate_max_repairs(max_repairs: Any) -> int:
    if (
        isinstance(max_repairs, bool)
        or not isinstance(max_repairs, int)
        or max_repairs not in VLM_ALLOWED_MAX_REPAIRS
    ):
        raise ValueError(
            f"max_repairs must be exactly 0 or 1 (bool/non-int rejected); got {max_repairs!r}"
        )
    return max_repairs


def _image_reference_payload(
    image_id: str,
    image_payload: Any = None,
    image_bytes: bytes | None = None,
    image_url: str | None = None,
) -> dict[str, Any]:
    ref: dict[str, Any] = {"image_id": image_id}
    if image_payload is not None:
        ref["image_payload"] = image_payload
    if image_bytes is not None:
        ref["image_bytes"] = image_bytes
    if image_url is not None:
        ref["image_url"] = image_url
    return ref


def build_vlm_repair_messages(
    prev_output: str,
    contract_violations: Sequence[str] | None = None,
    errors: Sequence[str] | None = None,
    *,
    image_id: str,
    image_payload: Any = None,
    image_bytes: bytes | None = None,
    image_url: str | None = None,
    semantic_findings: Sequence[str] | None = None,
    system_instruction: str | None = None,
) -> dict[str, Any]:
    """构建唯一一轮修复回喂的 messages payload（Correction 1 + #402 单预算合并）。

    - ``system`` / ``messages[0].content`` 默认逐字使用 ``VLM_SYSTEM_INSTRUCTION_V2_V3``
      （向后兼容既有测试）；调用方可传 ``system_instruction=VLM_SYSTEM_INSTRUCTION_V2_V4``
      走带 R-V5 的新提示词；
    - user turn 逐字包含上一轮原始输出 ``prev_output``、``contract_violations``、``errors``、
      ``semantic_findings``（语义 blocking 发现逐字携带；仅在非空时出现该节）与三条修复约束；
    - 同样的图片引用（``image_id`` + ``image_payload``/``image_bytes``/``image_url``）
      放进返回 payload，live caller 必须把同一张图重新发给模型（缺参数/缺图无法诚实修复）。
    """
    if not isinstance(image_id, str) or not image_id.strip():
        raise ValueError("build_vlm_repair_messages requires a non-empty image_id")
    prev_text = prev_output if isinstance(prev_output, str) else str(prev_output)
    violations = [str(v) for v in (contract_violations or ())]
    errs = [str(e) for e in (errors or ())]
    sem_lines = [str(s) for s in (semantic_findings or ())]
    sys_instr = system_instruction or VLM_SYSTEM_INSTRUCTION_V2_V3

    def _bullets(items: Sequence[str]) -> str:
        if not items:
            return "(none)"
        return "\n".join(f"- {it}" for it in items)

    user_parts: list[str] = [
        f"【上一轮原始输出 prev_output（原样回喂，image_id={image_id}）】\n"
        f"{prev_text}\n\n",
        "【上一轮合同违规 contract_violations】\n"
        f"{_bullets(violations)}\n\n",
        "【上一轮校验错误 errors】\n"
        f"{_bullets(errs)}\n\n",
    ]
    if sem_lines:
        user_parts.append(
            "【上一轮语义门禁阻塞项 semantic_blocking_findings（逐条照做：要么在 features[] "
            "用允许的既有特征类型建模，要么新增一条 blocking=true、status=\"open\" 且 question "
            "以 \"unmodeled_structural_dimension:\" 开头并点名该尺寸的 open_question；"
            "严禁发明新特征类型或降级为外观细节）】\n"
            f"{_bullets(sem_lines)}\n\n"
        )
    user_parts.append(
        "【三条修复约束（必须全部照做）】\n"
        + "\n".join(_REPAIR_CONSTRAINTS)
        + "\n\n"
        "请重新查看随本消息附带的**同一张图片**（同一 image_id、同一图像内容），"
        "只修正上面列出的违规/错误后输出一个完整、合法的 PartSpec v2 JSON 对象；"
        "只返回 JSON，不要 Markdown 代码围栏或任何解释文字。"
    )
    user_text = "".join(user_parts)
    image_ref = _image_reference_payload(image_id, image_payload, image_bytes, image_url)
    return {
        "system": sys_instr,
        "image_id": image_id,
        "image": image_ref,
        "image_payload": image_payload,
        "image_bytes": image_bytes,
        "image_url": image_url,
        "prev_output": prev_text,
        "contract_violations": violations,
        "errors": errs,
        "semantic_findings": sem_lines,
        "constraints": list(_REPAIR_CONSTRAINTS),
        "messages": [
            {"role": "system", "content": sys_instr},
            {"role": "user", "content": user_text},
        ],
    }


@dataclass
class VLMAttemptRecord:
    """一轮 VLM 输出的留痕（Correction 4：两轮都保留 raw output + SHA-256 + check，绝不覆盖）。"""

    round_index: int
    raw_output: str
    sha256: str
    check: VLMOutputCheck
    parse_ok: bool = True
    parse_error: str | None = None
    json_repair_attempts: int = 0
    repairs_applied: list[str] = field(default_factory=list)
    #: #402 语义门禁报告（JSON 无效或 ambiguity_refusal=True 时为 None）。
    semantic_report: VLMSemanticReport | None = None

    @property
    def raw_text(self) -> str:
        return self.raw_output

    @property
    def semantic_blocking_count(self) -> int:
        sem = self.semantic_report
        return int(sem.blocking_count) if sem is not None else 0

    @property
    def valid_clean(self) -> bool:
        c = self.check
        sem = self.semantic_report
        return bool(
            c.ok
            and not c.ambiguity_refusal
            and not c.errors
            and not c.contract_violations
            and (sem is None or sem.ok)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "round_index": self.round_index,
            "raw_output": self.raw_output,
            "raw_text": self.raw_output,
            "raw_output_chars": len(self.raw_output),
            "sha256": self.sha256,
            "parse_ok": self.parse_ok,
            "parse_error": self.parse_error,
            "json_repair_attempts": self.json_repair_attempts,
            "repairs_applied": list(self.repairs_applied),
            "check": self.check.to_dict(),
            "semantic_report": (
                self.semantic_report.to_dict() if self.semantic_report is not None else None
            ),
        }


@dataclass
class VLMRepairResult:
    """1 轮修复回喂结果。

    最终 ``status`` 完全归 ``drawing_intake`` 的 safe_gate 映射所有；这里只暴露
    ``repaired_ok`` / ``valid_clean`` / ``final_check`` 等事实，不另造竞争状态词表。
    """

    image_id: str
    max_repairs: int
    repair_rounds: int
    repaired_ok: bool
    final_check: VLMOutputCheck
    final_raw_output: str
    attempts: tuple[VLMAttemptRecord, ...]
    call_count: int = 0
    #: #402：最终轮语义门禁报告；JSON 无效或 ambiguity_refusal=True 时为 None。
    final_semantic_report: VLMSemanticReport | None = None

    @property
    def semantic_report(self) -> VLMSemanticReport | None:
        """Alias of ``final_semantic_report`` (final-round semantic gate report)."""
        return self.final_semantic_report

    @property
    def valid_clean(self) -> bool:
        c = self.final_check
        sem = self.final_semantic_report
        return bool(
            c.ok
            and not c.ambiguity_refusal
            and not c.errors
            and not c.contract_violations
            and (sem is None or sem.ok)
        )

    @property
    def final_spec(self) -> dict[str, Any] | None:
        return self.final_check.spec

    @property
    def final_attempt(self) -> VLMAttemptRecord:
        return self.attempts[-1]

    @property
    def ambiguity_refusal(self) -> bool:
        return bool(self.final_check.ambiguity_refusal)

    @property
    def repair_call_count(self) -> int:
        return self.repair_rounds

    def to_dict(self) -> dict[str, Any]:
        return {
            "image_id": self.image_id,
            "max_repairs": self.max_repairs,
            "repair_rounds": self.repair_rounds,
            "repaired_ok": self.repaired_ok,
            "valid_clean": self.valid_clean,
            "ambiguity_refusal": self.ambiguity_refusal,
            "call_count": self.call_count,
            "repair_call_count": self.repair_call_count,
            "final_raw_output": self.final_raw_output,
            "final_attempt_sha256": self.final_attempt.sha256 if self.attempts else "",
            "final_check": self.final_check.to_dict(),
            "final_semantic_report": (
                self.final_semantic_report.to_dict()
                if self.final_semantic_report is not None
                else None
            ),
            "attempts": [a.to_dict() for a in self.attempts],
        }


def _coerce_vlm_raw_output(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, Mapping):
        for key in ("raw_output", "raw_text", "text", "output"):
            v = value.get(key)
            if isinstance(v, str):
                return v
    raw_attr = getattr(value, "raw_text", None)
    if isinstance(raw_attr, str):
        return raw_attr
    return str(value)


def _failed_json_check(message: str, confidence_threshold: float) -> VLMOutputCheck:
    return VLMOutputCheck(
        spec=None,
        ok=False,
        status="invalid_output",
        blocks_codegen=True,
        contract_violations=[],
        normalizations=[],
        errors=[message],
        validation=None,
        downgrade=None,
        clarification_questions=[],
        confidence_threshold=float(confidence_threshold),
        ambiguity_refusal=False,
    )


def _make_vlm_attempt(
    *,
    round_index: int,
    raw_output: str,
    confidence_threshold: float,
    expected_image_ids: Sequence[str],
) -> VLMAttemptRecord:
    sha = hashlib.sha256(raw_output.encode("utf-8")).hexdigest()
    if not raw_output.strip():
        return VLMAttemptRecord(
            round_index=round_index,
            raw_output=raw_output,
            sha256=sha,
            check=_failed_json_check("invalid_json: empty VLM output", confidence_threshold),
            parse_ok=False,
            parse_error="empty VLM output",
        )
    try:
        value, repair_attempts, repairs = parse_json_strict(raw_output)
    except JSONParseError as exc:
        msg = f"invalid_json: {exc}"
        return VLMAttemptRecord(
            round_index=round_index,
            raw_output=raw_output,
            sha256=sha,
            check=_failed_json_check(msg, confidence_threshold),
            parse_ok=False,
            parse_error=str(exc),
            json_repair_attempts=int(getattr(exc, "json_repair_attempts", 0) or 0),
            repairs_applied=list(getattr(exc, "repairs", []) or []),
        )
    check = check_vlm_output(
        value,
        confidence_threshold=confidence_threshold,
        expected_image_ids=list(expected_image_ids),
    )
    # #402 Correction 3：JSON 无效（spec is None）或诚实拒猜（ambiguity_refusal=True）时
    # 跳过语义门禁；其余情况每轮都与 check_vlm_output 一起跑 check_vlm_semantics。
    semantic_report: VLMSemanticReport | None = None
    if check.spec is not None and not check.ambiguity_refusal:
        semantic_report = check_vlm_semantics(check.spec)
    return VLMAttemptRecord(
        round_index=round_index,
        raw_output=raw_output,
        sha256=sha,
        check=check,
        parse_ok=True,
        parse_error=None,
        json_repair_attempts=int(repair_attempts),
        repairs_applied=list(repairs),
        semantic_report=semantic_report,
    )


def run_vlm_with_one_repair(
    call_vlm: Callable[..., Any],
    *,
    image_id: str,
    image_payload: Any = None,
    image_bytes: bytes | None = None,
    image_url: str | None = None,
    max_repairs: int = 1,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    expected_image_ids: Sequence[str] | None = None,
    extra_user_text: str = "",
    system_instruction: str | None = None,
    prompt_version: str | None = None,
) -> VLMRepairResult:
    """跑 1 轮 VLM 识别 + 最多 1 轮错误回喂修复（Pachat #394 全部 4 条修正 + #402 修正 3）。

    ``call_vlm`` 由调用方注入（测试用 fake，零外部调用）；以关键字收到 ``system``
    （默认 ``VLM_SYSTEM_INSTRUCTION_V2_V3``，保持既有调用/测试向后兼容；传入
    ``system_instruction=VLM_SYSTEM_INSTRUCTION_V2_V4`` 则走带 R-V5 的新提示词）、
    ``messages``、``image_id``、``image_payload``/``image_bytes``/``image_url`` 与
    ``round_index``（1 或 2）。两轮调用始终携带**同一张图片与同一 image_id**。
    返回 raw 文本（或含 ``raw_text`` 的对象）。

    #402 Correction 3（单预算合并修复）：
    - 每轮解析成功后同时跑 ``check_vlm_output`` 与 ``check_vlm_semantics``
      （JSON 无效或 ``ambiguity_refusal=True`` 时跳过语义检查）；
    - 第 1 轮有结构错误/违规 OR 语义 ``blocking`` 发现，且 ``max_repairs == 1`` →
      两类发现**合并进同一次修复回喂**（``build_vlm_repair_messages`` 逐字携带），
      修复预算**严格总共 1 轮**；
    - 第 2 轮（唯一修复轮）后再次同时跑两项检查：只要 ``ambiguity_refusal=True``
      或仍有/新出现任何结构错误/违规或语义 ``blocking`` 发现 →
      ``repaired_ok=False``，绝不跑第 3 轮。

    其它既有约束：
    - ``max_repairs`` 只允许 0 或 1，其余（含 bool/non-int）立即 ``ValueError``；
    - 第 1 轮 ``ambiguity_refusal=True`` → 短路，绝不修（``repair_rounds=0``）；
    - 第 1 轮结构+语义都干净 → 0 轮修复直通；
    - ``repaired_ok`` 必须排除 ``ambiguity_refusal``；第 2 轮仍失败绝不跑第 3 轮。
    """
    max_repairs = _validate_max_repairs(max_repairs)
    if not callable(call_vlm):
        raise TypeError("call_vlm must be callable")
    if not isinstance(image_id, str) or not image_id.strip():
        raise ValueError("run_vlm_with_one_repair requires a non-empty image_id")

    sys_instr = system_instruction or VLM_SYSTEM_INSTRUCTION_V2_V3
    ver_label = prompt_version or (
        VLM_PROMPT_VERSION_V2_V4
        if sys_instr == VLM_SYSTEM_INSTRUCTION_V2_V4
        else VLM_PROMPT_VERSION_V2_V3
    )

    exp_ids = (
        [str(x) for x in expected_image_ids]
        if expected_image_ids is not None
        else [image_id]
    )
    if image_id not in exp_ids:
        exp_ids.append(image_id)

    round1_user = (
        f"请识别随本消息提供的工程图/产品照片（image_id={image_id}），"
        f"严格按照系统提示词 {ver_label} 输出一个完整的 PartSpec v2 JSON 对象。"
        "只返回 JSON，不要 Markdown 代码围栏或解释文字。"
    )
    extra = str(extra_user_text or "").strip()
    if extra:
        round1_user = f"{round1_user}\n用户补充文字（仅作参考）：{extra}"

    round1_payload: dict[str, Any] = {
        "system": sys_instr,
        "image_id": image_id,
        "image": _image_reference_payload(image_id, image_payload, image_bytes, image_url),
        "image_payload": image_payload,
        "image_bytes": image_bytes,
        "image_url": image_url,
        "messages": [
            {"role": "system", "content": sys_instr},
            {"role": "user", "content": round1_user},
        ],
        "round_index": 1,
    }
    raw1 = _coerce_vlm_raw_output(call_vlm(**round1_payload))
    attempt1 = _make_vlm_attempt(
        round_index=1,
        raw_output=raw1,
        confidence_threshold=confidence_threshold,
        expected_image_ids=exp_ids,
    )
    attempts: list[VLMAttemptRecord] = [attempt1]
    check1 = attempt1.check
    calls = 1

    def _finish(rounds: int, ok: bool, final_attempt: VLMAttemptRecord) -> VLMRepairResult:
        return VLMRepairResult(
            image_id=image_id,
            max_repairs=max_repairs,
            repair_rounds=rounds,
            repaired_ok=bool(ok),
            final_check=final_attempt.check,
            final_raw_output=final_attempt.raw_output,
            attempts=tuple(attempts),
            call_count=calls,
            final_semantic_report=final_attempt.semantic_report,
        )

    # 短路 1：第 1 轮诚实拒猜（ambiguity_refusal=True）→ 绝不触发修复。
    if check1.ambiguity_refusal:
        return _finish(0, False, attempt1)

    sem1 = attempt1.semantic_report
    structural1_ok = bool(
        check1.ok and not check1.errors and not check1.contract_violations
    )
    semantic1_ok = sem1 is None or sem1.ok

    # 短路 2：第 1 轮结构 + 语义都干净 → 0 轮修复直通。
    if structural1_ok and semantic1_ok:
        return _finish(0, False, attempt1)

    # 第 1 轮失败但 max_repairs=0 → 不修，原样返回失败事实。
    if max_repairs == 0:
        return _finish(0, False, attempt1)

    # 唯一允许的 1 轮修复回喂：携带同一张图片与同一 image_id；
    # #402 修正 3：结构错误 + 语义 blocking 发现合并进同一次修复（预算仍严格 1 轮）。
    semantic_lines: list[str] = []
    if sem1 is not None:
        semantic_lines = [
            f.to_repair_line() for f in sem1.findings if f.severity == "blocking"
        ]
    repair_payload = build_vlm_repair_messages(
        raw1,
        list(check1.contract_violations),
        list(check1.errors),
        image_id=image_id,
        image_payload=image_payload,
        image_bytes=image_bytes,
        image_url=image_url,
        semantic_findings=semantic_lines,
        system_instruction=sys_instr,
    )
    repair_payload["round_index"] = 2
    raw2 = _coerce_vlm_raw_output(call_vlm(**repair_payload))
    attempt2 = _make_vlm_attempt(
        round_index=2,
        raw_output=raw2,
        confidence_threshold=confidence_threshold,
        expected_image_ids=exp_ids,
    )
    attempts.append(attempt2)
    calls = 2
    check2 = attempt2.check
    sem2 = attempt2.semantic_report
    # Correction 2 + #402：repaired_ok 必须排除 ambiguity_refusal；
    # 第 2 轮仍有/新出现结构错误、合同违规或语义 blocking → repaired_ok=False（绝不跑第 3 轮）。
    repaired_ok = bool(
        check2.ok
        and not check2.ambiguity_refusal
        and not check2.errors
        and not check2.contract_violations
        and (sem2 is None or sem2.ok)
    )
    return _finish(1, repaired_ok, attempt2)


# ---------------------------------------------------------------------------
# Live VLM adapter（可注入 provider / 默认禁用 / 审计落盘 / fail-closed）
# ---------------------------------------------------------------------------
#: Pachat #406 批准的 Live VLM Adapter：
#:   * 默认 ``enabled=False``，禁用时零 provider 调用、零网络；
#:   * 必须显式 ``enabled=True`` + 注入 provider callable/protocol；
#:   * 本类自身**不发任何 HTTP/网络请求**，provider 是唯一出口边界；
#:   * 直接委托 ``run_vlm_with_one_repair``（v2-v4 提示词 + 严格 1 轮合并修复预算）；
#:   * 每轮都留痕：prompt_version / prompt_sha256 / image_id / image_sha256 /
#:     model_name / temperature / attempt_index / repair_rounds / raw output +
#:     raw_output_sha256 / UTC timestamp / redacted error；可选写入 ``audit_dir``；
#:   * provider 超时/异常/空输出/非字符串垃圾 → 立即 fail-closed
#:     （``LIVE_VLM_PROVIDER_ERROR``），绝不回退 v2-v3 / replay / mock；
#:   * API key 只能来自环境变量/安全注入，绝不硬编码、绝不进日志/审计 JSON/返回值。
LIVE_VLM_NOT_AUTHORIZED_CODE = "LIVE_VLM_NOT_AUTHORIZED"
LIVE_VLM_PROVIDER_ERROR_CODE = "LIVE_VLM_PROVIDER_ERROR"
LIVE_VLM_AUDIT_FILE_PREFIX = "vlm-audit-attempt"


class VLMLiveAdapterError(VLMError):
    """Live VLM adapter 基础异常（fail-closed，不隐式联网）。"""


class VLMLiveNotAuthorizedError(VLMLiveAdapterError):
    """默认禁用 / 未注入 provider：立即 fail-closed，零 provider 调用、零网络。"""

    def __init__(
        self, message: str | None = None, *, details: dict[str, Any] | None = None
    ) -> None:
        msg = message or (
            "live VLM adapter is disabled by default (enabled=False) or no provider callable "
            "was injected; fail-closed with zero provider invocations and zero network calls"
        )
        det: dict[str, Any] = {
            "live_vlm_call": False,
            "provider_call_count": 0,
            "disabled": True,
        }
        if details:
            det.update(details)
        super().__init__(
            msg, code=LIVE_VLM_NOT_AUTHORIZED_CODE, retryable=False, details=det
        )


class VLMLiveProviderError(VLMLiveAdapterError):
    """注入的 provider 超时/异常/空输出/非字符串垃圾（内部用于立即中止修复循环）。"""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            code=LIVE_VLM_PROVIDER_ERROR_CODE,
            retryable=False,
            details=details,
        )


@dataclass(frozen=True)
class VLMProviderRequest:
    """一次注入式 provider 调用（第 1 轮或唯一修复轮）的请求对象。

    只包含 provider 构造请求所需的信息；**没有任何 api_key / Authorization /
    凭据字段**。``system_instruction`` 是实际发送的 v2-v4 系统提示词原文，
    ``prompt_sha256`` 是其 UTF-8 字节的精确 SHA-256。
    """

    prompt_version: str
    prompt_sha256: str
    system_instruction: str = field(repr=False)
    messages: tuple[dict[str, Any], ...]
    image_id: str
    image_sha256: str | None
    image_bytes: bytes | None = field(default=None, repr=False)
    image_payload: Any = None
    image_url: str | None = None
    model_name: str = "injected-provider"
    temperature: float = DEFAULT_TEMPERATURE
    attempt_index: int = 1
    round_index: int = 1
    extra_user_text: str = ""

    @property
    def repair_rounds(self) -> int:
        """该次调用所属的修复轮数（第 1 轮=0，唯一修复轮=1）。"""
        return max(0, int(self.attempt_index) - 1)

    @property
    def is_repair_round(self) -> bool:
        return int(self.attempt_index) > 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_version": self.prompt_version,
            "prompt_sha256": self.prompt_sha256,
            "image_id": self.image_id,
            "image_sha256": self.image_sha256,
            "model_name": self.model_name,
            "temperature": self.temperature,
            "attempt_index": self.attempt_index,
            "round_index": self.round_index,
            "repair_rounds": self.repair_rounds,
            "messages": [dict(m) for m in self.messages],
        }


@dataclass(frozen=True)
class VLMProviderResponse:
    """注入 provider 可选返回的结构化响应。

    provider 也可以直接返回原始输出 ``str``；空输出/非 str 一律 fail-closed。
    """

    raw_output: str = ""
    model_name: str | None = None
    error: str | None = None
    finish_reason: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class VLMAuditRecord:
    """一次 provider 调用的可审计留痕（原始输出 + SHA-256 + 元数据；绝不含 Key）。"""

    attempt_index: int
    repair_rounds: int
    prompt_version: str
    prompt_sha256: str
    image_id: str
    image_sha256: str | None
    model_name: str
    temperature: float
    raw_output: str
    raw_output_sha256: str
    timestamp: str
    error: str | None = None
    ok: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_index": self.attempt_index,
            "round_index": self.attempt_index,
            "repair_rounds": self.repair_rounds,
            "prompt_version": self.prompt_version,
            "prompt_sha256": self.prompt_sha256,
            "image_id": self.image_id,
            "image_sha256": self.image_sha256,
            "model_name": self.model_name,
            "temperature": self.temperature,
            "raw_output": self.raw_output,
            "raw_output_sha256": self.raw_output_sha256,
            "timestamp": self.timestamp,
            "error": self.error,
            "ok": self.ok,
        }


@dataclass
class VLMLiveAdapterResult:
    """LiveVLMAdapter 一次完整运行的结果（第 1 轮 + 可选唯一修复轮）。"""

    ok: bool
    status: str  # valid_clean | repaired_ok | repair_failed | ambiguity_refusal | provider_error
    blocks_codegen: bool
    error_code: str | None
    error: str | None
    prompt_version: str
    prompt_sha256: str
    image_id: str
    image_sha256: str | None
    model_name: str
    temperature: float
    max_repairs: int
    repair_rounds: int
    call_count: int
    valid_clean: bool
    repaired_ok: bool
    ambiguity_refusal: bool
    final_check: VLMOutputCheck | None
    final_semantic_report: VLMSemanticReport | None
    audit_records: tuple[VLMAuditRecord, ...]
    audit_files: tuple[str, ...] = ()
    final_spec: dict[str, Any] | None = None
    repair: VLMRepairResult | None = None
    _redact_fn: Callable[[Any], str] | None = field(default=None, repr=False, compare=False)

    @property
    def repair_call_count(self) -> int:
        return int(self.repair_rounds)

    @property
    def provider_call_count(self) -> int:
        return int(self.call_count)

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe 结果摘要（原始输出/错误均已脱敏；不含任何 Key/请求头明文）。"""
        attempts_out: list[dict[str, Any]] = []
        audit_by_idx = {int(r.attempt_index): r for r in self.audit_records}
        if self.repair is not None:
            for att in self.repair.attempts:
                d = att.to_dict()
                rec = audit_by_idx.get(int(att.round_index))
                if rec is not None:
                    # 用已脱敏的审计留痕覆盖原始输出，避免任何 Key-like 文本外泄。
                    d["raw_output"] = rec.raw_output
                    d["raw_text"] = rec.raw_output
                    d["sha256"] = rec.raw_output_sha256
                    d["raw_output_sha256"] = rec.raw_output_sha256
                    d["audit"] = rec.to_dict()
                attempts_out.append(d)
        else:
            for rec in self.audit_records:
                attempts_out.append(rec.to_dict())
        last_rec = self.audit_records[-1] if self.audit_records else None
        out: dict[str, Any] = {
            "ok": self.ok,
            "status": self.status,
            "blocks_codegen": self.blocks_codegen,
            "error_code": self.error_code,
            "error": self.error,
            "prompt_version": self.prompt_version,
            "prompt_sha256": self.prompt_sha256,
            "image_id": self.image_id,
            "image_sha256": self.image_sha256,
            "model_name": self.model_name,
            "temperature": self.temperature,
            "max_repairs": self.max_repairs,
            "repair_rounds": self.repair_rounds,
            "repaired_ok": self.repaired_ok,
            "valid_clean": self.valid_clean,
            "ambiguity_refusal": self.ambiguity_refusal,
            "call_count": self.call_count,
            "provider_call_count": self.call_count,
            "repair_call_count": self.repair_rounds,
            "final_raw_output": last_rec.raw_output if last_rec is not None else "",
            "final_attempt_sha256": last_rec.raw_output_sha256 if last_rec is not None else "",
            "attempts": attempts_out,
            "audit_records": [r.to_dict() for r in self.audit_records],
            "audit_files": list(self.audit_files),
            "final_check": self.final_check.to_dict() if self.final_check is not None else None,
            "final_semantic_report": (
                self.final_semantic_report.to_dict()
                if self.final_semantic_report is not None
                else None
            ),
            "final_spec": copy.deepcopy(self.final_spec) if self.final_spec is not None else None,
        }
        if self._redact_fn is not None:
            return _redact_structure(out, self._redact_fn)
        return out


def _redact_structure(value: Any, redact_fn: Callable[[Any], str]) -> Any:
    """递归脱敏已解析的 Python 结构（只处理字符串值，不改结构/键名，不破坏 JSON）。"""
    if isinstance(value, str):
        return redact_fn(value)
    if isinstance(value, Mapping):
        return {str(k): _redact_structure(v, redact_fn) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_structure(v, redact_fn) for v in value]
    return value


@runtime_checkable
class LiveVLMProvider(Protocol):
    """注入式 live provider 协议：每次调用接收一个 VLMProviderRequest。"""

    def __call__(self, request: VLMProviderRequest) -> "str | VLMProviderResponse":
        ...


def _compute_image_sha256(image_bytes: bytes | None, image_payload: Any) -> str | None:
    if image_bytes is not None:
        return hashlib.sha256(image_bytes).hexdigest()
    if isinstance(image_payload, Mapping):
        for key in ("sha256", "image_sha256"):
            value = image_payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
    return None


class LiveVLMAdapter:
    """可注入、默认禁用、零隐式网络、可审计的 Live VLM 适配器（Pachat #406）。

    用法（测试/调用方必须显式两条都满足）：
      ``LiveVLMAdapter(enabled=True, provider=my_provider, model_name=..., temperature=0.0)``
    默认 ``enabled=False`` 时调用 ``run()`` 抛 ``VLMLiveNotAuthorizedError``
    （``LIVE_VLM_NOT_AUTHORIZED``），provider 零调用、零网络。
    """

    PROMPT_VERSION = VLM_PROMPT_VERSION_V2_V4
    SYSTEM_INSTRUCTION = VLM_SYSTEM_INSTRUCTION_V2_V4

    def __init__(
        self,
        *,
        enabled: bool = False,
        provider: Callable[[VLMProviderRequest], Any] | None = None,
        model_name: str = "injected-provider",
        temperature: float = DEFAULT_TEMPERATURE,
        max_repairs: int = 1,
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        audit_dir: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        extra_secrets: Iterable[str] = (),
        logger: logging.Logger | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.provider = provider
        self.model_name = str(model_name or "injected-provider").strip() or "injected-provider"
        try:
            self.temperature = float(temperature)
        except (TypeError, ValueError):
            raise ValueError(f"temperature must be numeric; got {temperature!r}") from None
        self.max_repairs = _validate_max_repairs(max_repairs)
        self.confidence_threshold = float(confidence_threshold)
        self.audit_dir = Path(audit_dir) if audit_dir is not None else None
        self.env = env
        self.logger = logger or logging.getLogger(LOGGER_NAME)
        self.call_count = 0
        env_map: Mapping[str, str] = env if env is not None else os.environ
        secrets: list[str] = []
        for candidate in [
            *collect_secrets(dict(env_map)),
            *list(extra_secrets),
            getattr(provider, "api_key", None),
            getattr(getattr(provider, "config", None), "api_key", None),
        ]:
            if isinstance(candidate, str) and len(candidate) >= 4 and candidate not in secrets:
                secrets.append(candidate)
        self._secrets: list[str] = secrets

    # -- redaction / helpers ------------------------------------------------
    def _redact(self, value: Any) -> str:
        return redact_text(value, self._secrets)

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    def _build_provider_request(
        self,
        kwargs: Mapping[str, Any],
        *,
        attempt_index: int,
        image_id: str,
        image_sha256: str | None,
        extra_user_text: str,
    ) -> VLMProviderRequest:
        system_instruction = str(kwargs.get("system") or VLM_SYSTEM_INSTRUCTION_V2_V4)
        prompt_sha256 = hashlib.sha256(system_instruction.encode("utf-8")).hexdigest()
        raw_messages = kwargs.get("messages") or []
        messages: list[dict[str, Any]] = []
        if isinstance(raw_messages, Sequence) and not isinstance(raw_messages, (str, bytes)):
            for m in raw_messages:
                if isinstance(m, Mapping):
                    messages.append(copy.deepcopy(dict(m)))
        return VLMProviderRequest(
            prompt_version=VLM_PROMPT_VERSION_V2_V4,
            prompt_sha256=prompt_sha256,
            system_instruction=system_instruction,
            messages=tuple(messages),
            image_id=str(kwargs.get("image_id") or image_id),
            image_sha256=image_sha256,
            image_bytes=kwargs.get("image_bytes"),
            image_payload=kwargs.get("image_payload"),
            image_url=kwargs.get("image_url"),
            model_name=self.model_name,
            temperature=self.temperature,
            attempt_index=attempt_index,
            round_index=int(kwargs.get("round_index") or attempt_index),
            extra_user_text=extra_user_text,
        )

    @staticmethod
    def _normalize_provider_response(
        resp: Any,
    ) -> tuple[str | None, str | None, str | None]:
        """Returns (raw_output, model_name_override, error)."""
        if isinstance(resp, VLMProviderResponse):
            if resp.error is not None and str(resp.error).strip():
                return None, resp.model_name, str(resp.error)
            if not isinstance(resp.raw_output, str):
                return (
                    None,
                    resp.model_name,
                    f"provider response raw_output must be str, got {type(resp.raw_output).__name__}",
                )
            return resp.raw_output, resp.model_name, None
        if isinstance(resp, str):
            return resp, None, None
        return (
            None,
            None,
            f"provider returned non-string output ({type(resp).__name__}); fail-closed",
        )

    def _make_audit_record(
        self,
        *,
        attempt_index: int,
        request: VLMProviderRequest,
        raw_output: str,
        error: str | None,
        ok: bool,
        model_name: str,
        timestamp: str,
    ) -> VLMAuditRecord:
        stored_raw = self._redact(raw_output) if raw_output else ""
        return VLMAuditRecord(
            attempt_index=int(attempt_index),
            repair_rounds=max(0, int(attempt_index) - 1),
            prompt_version=VLM_PROMPT_VERSION_V2_V4,
            prompt_sha256=request.prompt_sha256,
            image_id=request.image_id,
            image_sha256=request.image_sha256,
            model_name=model_name or self.model_name,
            temperature=self.temperature,
            raw_output=stored_raw,
            raw_output_sha256=hashlib.sha256(stored_raw.encode("utf-8")).hexdigest(),
            timestamp=timestamp,
            error=error,
            ok=ok,
        )

    def _persist_audit_record(self, record: VLMAuditRecord, target_dir: Path | None) -> str | None:
        if target_dir is None:
            return None
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            stamp = (
                record.timestamp.replace("-", "")
                .replace(":", "")
                .replace(".", "")
                .replace("+", "")
            )
            safe_iid = re.sub(r"[^A-Za-z0-9_.-]+", "_", record.image_id)[:48] or "image"
            name = (
                f"{LIVE_VLM_AUDIT_FILE_PREFIX}-{record.attempt_index}-{safe_iid}-"
                f"{stamp}-{uuid.uuid4().hex[:8]}.json"
            )
            path = target_dir / name
            # record.raw_output / record.error were already redacted before this
            # method; re-running redact_text on serialized JSON could corrupt
            # JSON escapes, so the JSON is written as-is.
            text = json.dumps(record.to_dict(), ensure_ascii=False, indent=2, sort_keys=True)
            path.write_text(text + "\n", encoding="utf-8")
            return str(path)
        except OSError as exc:
            self.logger.warning(
                "vlm_live_audit_write_failed error=%s",
                self._redact(f"{type(exc).__name__}: {exc}"),
            )
            return None

    # -- main entrypoint ----------------------------------------------------
    def run(
        self,
        image_bytes: bytes | bytearray | None = None,
        *,
        image_id: str,
        image_payload: Any = None,
        image_url: str | None = None,
        extra_user_text: str = "",
        expected_image_ids: Sequence[str] | None = None,
        audit_dir: str | Path | None = None,
    ) -> VLMLiveAdapterResult:
        """跑第 1 轮 +（必要时）唯一 1 轮修复；每轮留痕，可写入 audit_dir。

        - ``enabled`` 默认 False 或未注入 callable provider → 立即抛
          ``VLMLiveNotAuthorizedError``（零 provider 调用、零网络）；
        - provider 超时/异常/空输出/非字符串 → 返回结构化 ``provider_error``
          结果（``LIVE_VLM_PROVIDER_ERROR``, ``blocks_codegen=True``, ``ok=False``）；
        - 最终仍结构错误/语义 blocking/ambiguity_refusal → ``valid_clean=False``,
          ``blocks_codegen=True``（绝无第 3 轮）。
        """
        if not self.enabled:
            raise VLMLiveNotAuthorizedError()
        if not callable(self.provider):
            raise VLMLiveNotAuthorizedError(
                "live VLM adapter enabled=True requires an injected provider callable; "
                "fail-closed with zero provider invocations and zero network calls"
            )
        if not isinstance(image_id, str) or not image_id.strip():
            raise ValueError("LiveVLMAdapter.run requires a non-empty image_id")
        if image_bytes is not None and not isinstance(image_bytes, (bytes, bytearray, memoryview)):
            raise TypeError("image_bytes must be bytes-like or None")
        raw_image_bytes = bytes(image_bytes) if image_bytes is not None else None
        image_sha256 = _compute_image_sha256(raw_image_bytes, image_payload)
        target_dir = Path(audit_dir) if audit_dir is not None else self.audit_dir
        default_prompt_sha = hashlib.sha256(
            VLM_SYSTEM_INSTRUCTION_V2_V4.encode("utf-8")
        ).hexdigest()

        audit_records: list[VLMAuditRecord] = []
        audit_files: list[str] = []
        provider_calls = 0

        def _record_and_persist(rec: VLMAuditRecord) -> None:
            audit_records.append(rec)
            saved = self._persist_audit_record(rec, target_dir)
            if saved:
                audit_files.append(saved)

        def _raise_provider_error(
            *, attempt_index: int, request: VLMProviderRequest, message: str, model_name: str
        ) -> None:
            redacted = self._redact(message)
            rec = self._make_audit_record(
                attempt_index=attempt_index,
                request=request,
                raw_output="",
                error=redacted,
                ok=False,
                model_name=model_name,
                timestamp=self._utc_now(),
            )
            _record_and_persist(rec)
            self.logger.warning(
                "vlm_live_provider_error attempt=%d image_id=%s error=%s",
                attempt_index,
                request.image_id,
                redacted,
            )
            raise VLMLiveProviderError(
                f"live VLM provider failed on attempt {attempt_index}: {redacted}",
                details={
                    "attempt_index": attempt_index,
                    "image_id": request.image_id,
                    "provider_call_count": provider_calls,
                    "blocks_codegen": True,
                },
            )

        def _call_provider(**kwargs: Any) -> str:
            nonlocal provider_calls
            attempt_index = len(audit_records) + 1
            request = self._build_provider_request(
                kwargs,
                attempt_index=attempt_index,
                image_id=image_id,
                image_sha256=image_sha256,
                extra_user_text=extra_user_text,
            )
            provider_calls += 1
            self.call_count += 1
            try:
                resp = self.provider(request)  # type: ignore[misc]
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                _raise_provider_error(
                    attempt_index=attempt_index,
                    request=request,
                    message=detail,
                    model_name=self.model_name,
                )
            raw_output, resp_model, resp_error = self._normalize_provider_response(resp)
            model_used = str(resp_model or self.model_name).strip() or self.model_name
            if resp_error is not None:
                _raise_provider_error(
                    attempt_index=attempt_index,
                    request=request,
                    message=resp_error,
                    model_name=model_used,
                )
            if not isinstance(raw_output, str) or not raw_output.strip():
                _raise_provider_error(
                    attempt_index=attempt_index,
                    request=request,
                    message="live VLM provider returned empty output; fail-closed",
                    model_name=model_used,
                )
            rec = self._make_audit_record(
                attempt_index=attempt_index,
                request=request,
                raw_output=raw_output,
                error=None,
                ok=True,
                model_name=model_used,
                timestamp=self._utc_now(),
            )
            _record_and_persist(rec)
            self.logger.info(
                "vlm_live_attempt attempt=%d image_id=%s model=%s prompt_version=%s "
                "prompt_sha256=%s image_sha256=%s output_chars=%d",
                attempt_index,
                request.image_id,
                model_used,
                rec.prompt_version,
                rec.prompt_sha256[:16],
                (rec.image_sha256 or "")[:16],
                len(raw_output),
            )
            return raw_output

        try:
            repair_result = run_vlm_with_one_repair(
                _call_provider,
                image_id=image_id,
                image_payload=image_payload,
                image_bytes=raw_image_bytes,
                image_url=image_url,
                max_repairs=self.max_repairs,
                confidence_threshold=self.confidence_threshold,
                expected_image_ids=expected_image_ids,
                extra_user_text=extra_user_text,
                system_instruction=VLM_SYSTEM_INSTRUCTION_V2_V4,
                prompt_version=VLM_PROMPT_VERSION_V2_V4,
            )
        except VLMLiveProviderError as exc:
            err = self._redact(str(exc))
            first_rec = audit_records[0] if audit_records else None
            return VLMLiveAdapterResult(
                ok=False,
                status="provider_error",
                blocks_codegen=True,
                error_code=LIVE_VLM_PROVIDER_ERROR_CODE,
                error=err,
                prompt_version=VLM_PROMPT_VERSION_V2_V4,
                prompt_sha256=first_rec.prompt_sha256 if first_rec is not None else default_prompt_sha,
                image_id=image_id,
                image_sha256=image_sha256,
                model_name=(first_rec.model_name if first_rec is not None else self.model_name),
                temperature=self.temperature,
                max_repairs=self.max_repairs,
                repair_rounds=max(0, provider_calls - 1),
                call_count=provider_calls,
                valid_clean=False,
                repaired_ok=False,
                ambiguity_refusal=False,
                final_check=None,
                final_semantic_report=None,
                audit_records=tuple(audit_records),
                audit_files=tuple(audit_files),
                final_spec=None,
                repair=None,
                _redact_fn=self._redact,
            )

        valid_clean = bool(repair_result.valid_clean)
        repaired_ok = bool(repair_result.repaired_ok)
        ambiguity = bool(repair_result.ambiguity_refusal)
        repair_rounds = int(repair_result.repair_rounds)
        if valid_clean:
            status = "repaired_ok" if repair_rounds >= 1 else "valid_clean"
        elif ambiguity:
            status = "ambiguity_refusal"
        else:
            status = "repair_failed"
        first_rec = audit_records[0] if audit_records else None
        return VLMLiveAdapterResult(
            ok=valid_clean,
            status=status,
            blocks_codegen=not valid_clean,
            error_code=None,
            error=None,
            prompt_version=VLM_PROMPT_VERSION_V2_V4,
            prompt_sha256=first_rec.prompt_sha256 if first_rec is not None else default_prompt_sha,
            image_id=image_id,
            image_sha256=image_sha256,
            model_name=(audit_records[-1].model_name if audit_records else self.model_name),
            temperature=self.temperature,
            max_repairs=self.max_repairs,
            repair_rounds=repair_rounds,
            call_count=int(repair_result.call_count),
            valid_clean=valid_clean,
            repaired_ok=repaired_ok,
            ambiguity_refusal=ambiguity,
            final_check=repair_result.final_check,
            final_semantic_report=repair_result.final_semantic_report,
            audit_records=tuple(audit_records),
            audit_files=tuple(audit_files),
            final_spec=(
                _redact_structure(copy.deepcopy(repair_result.final_spec), self._redact)
                if repair_result.final_spec is not None
                else None
            ),
            repair=repair_result,
            _redact_fn=self._redact,
        )


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------
VLMTransport = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, str]]


def _default_transport(
    url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
) -> tuple[int, str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - configured endpoint
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
        return int(exc.code), body
    except TimeoutError:
        raise VLMTransportError("VLM transport timeout", code="timeout", retryable=True) from None
    except Exception as exc:  # urllib errors do not carry request headers; caller redacts anyway
        raise VLMTransportError(
            f"VLM transport error: {type(exc).__name__}: {exc}", code="network_error", retryable=True
        ) from None


# ---------------------------------------------------------------------------
# Provider protocol
# ---------------------------------------------------------------------------
@runtime_checkable
class VLMProvider(Protocol):
    """厂商无关的 VLM 协议（结构化鸭子类型）。"""

    provider_name: str
    real_vlm_connected: bool
    call_count: int

    def describe(self) -> dict[str, Any]:
        """返回安全状态摘要（provider/model/real_vlm_connected/...，绝不含 Key）。"""
        ...

    def recognize(
        self,
        images: "VLMImage | Sequence[VLMImage]",
        *,
        text: str = "",
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ) -> VLMResult:
        ...


# ---------------------------------------------------------------------------
# Base client（共享校验 / 重试 / 脱敏 / 输出门禁）
# ---------------------------------------------------------------------------
class _BaseVLMClient:
    provider_name = "base"

    def __init__(
        self,
        config: VLMConfig,
        *,
        transport: VLMTransport | None = None,
        secrets: Iterable[str] = (),
        logger: logging.Logger | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.config = config
        self._transport: VLMTransport = transport or _default_transport
        self.logger = logger or logging.getLogger(LOGGER_NAME)
        self._secrets = [s for s in [config.api_key, *list(secrets)] if s]
        self._filter = install_redacting_filter(self.logger, self._secrets)
        self._sleep: Callable[[float], None] = sleep_fn or time.sleep
        self.call_count = 0

    # -- status -------------------------------------------------------------
    @property
    def real_vlm_connected(self) -> bool:
        return bool(self.config.api_key and self.config.model)

    def describe(self) -> dict[str, Any]:
        d = self.config.safe_dict()
        d["provider"] = self.provider_name
        d["real_vlm_connected"] = self.real_vlm_connected
        d["status"] = "configured" if self.real_vlm_connected else "not_configured"
        return d

    # -- redaction ----------------------------------------------------------
    def _redact(self, value: Any) -> str:
        return redact_text(value, self._secrets)

    def _redact_body(self, body: Any, images: Sequence[VLMImage]) -> str:
        snippet = self._redact(str(body or "")[:300])
        for img in images:
            try:
                b64 = img.to_base64()
            except Exception:
                continue
            if b64 and b64 in snippet:
                snippet = snippet.replace(b64, "[IMAGE_REDACTED]")
        return snippet

    # -- request helpers ----------------------------------------------------
    def _validate_ready(self) -> None:
        if not self.config.api_key or not self.config.model:
            raise VLMNotConfiguredError(
                provider=self.provider_name,
                reason="api_key or model is missing",
            )

    def _coerce_images(self, images: "VLMImage | Sequence[VLMImage]") -> list[VLMImage]:
        if isinstance(images, VLMImage):
            imgs = [images]
        elif isinstance(images, Sequence) and not isinstance(images, (str, bytes, bytearray)):
            imgs = list(images)
        else:
            raise VLMInvalidImageError(
                "images must be a VLMImage or a sequence of VLMImage", rejection="invalid_image_object"
            )
        if not imgs:
            raise VLMInvalidImageError("at least one image is required", rejection="no_images")
        for img in imgs:
            if not isinstance(img, VLMImage):
                raise VLMInvalidImageError(
                    "images must contain VLMImage instances", rejection="invalid_image_object"
                )
            if img.size_bytes > self.config.max_image_bytes:
                raise VLMInvalidImageError(
                    f"image {img.image_id} is {img.size_bytes} bytes; max allowed is "
                    f"{self.config.max_image_bytes} bytes",
                    rejection="file_too_large",
                    size_bytes=img.size_bytes,
                    max_image_bytes=self.config.max_image_bytes,
                )
        return imgs

    def _backoff(self, attempt: int) -> None:
        delay = self.config.retry_backoff_seconds * (2 ** (attempt - 1))
        if delay > 0:
            self._sleep(delay)

    def _request_with_retry(
        self,
        imgs: Sequence[VLMImage],
        user_text: str,
        *,
        max_output_tokens: int | None,
        temperature: float | None,
    ) -> tuple[int, str, int, str, list[str], list[dict[str, Any]]]:
        """按模型回退链顺序发请求。

        返回 ``(status, body, attempts, model_used, attempted_chain, failures)``。

        尝试预算：``max_attempts = 1 + config.max_retries``（默认 3，硬上限 4，配置更大
        也会在 ``VLMConfig`` 里被钳制到 ``MAX_RETRIES_HARD_CAP``）。第 k 次尝试使用
        ``chain[min(k-1, len(chain)-1)]``：
          * 遇到可重试瞬态错误（503/429/408/5xx/超时/网络抖动）→ 立即换链中下一个模型；
          * 链已耗尽 → 重试链尾模型（指数退避）；
          * 非瞬态错误（400/401/403 等、非重试传输错误）→ 立即终止，不跨模型掩盖；
          * 200 但信封/JSON 不可解析、安全拦截、合同违规 → 在 ``recognize`` 后段按原策略
            处理，不触发模型回退。

        每个失败模型都记录脱敏后的 ``{model, attempt, status, code, retryable}``，
        绝不记录响应正文、API Key 或图片 base64。
        """
        chain = self.config.model_chain or (self.config.model,)
        max_attempts = 1 + self.config.max_retries
        attempted: list[str] = []
        failures: list[dict[str, Any]] = []
        timeout = self.config.timeout
        err: VLMError | None = None
        for attempt in range(1, max_attempts + 1):
            model = chain[min(attempt - 1, len(chain) - 1)]
            url = self._endpoint_url(model)
            headers = self._headers()
            payload = self._build_payload(
                imgs,
                user_text,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
                model=model,
            )
            redacted = redact_headers(headers)
            if model not in attempted:
                attempted.append(model)
            self.logger.info(
                "vlm_request provider=%s model=%s url=%s headers=%s images=%d image_bytes=%d "
                "image_sha256=%s text_chars=%d attempt=%d/%d",
                self.provider_name,
                model,
                url,
                redacted,
                len(imgs),
                sum(i.size_bytes for i in imgs),
                [i.sha256[:12] for i in imgs],
                len(user_text),
                attempt,
                max_attempts,
            )
            self.call_count += 1
            try:
                status, body = self._transport(url, headers, payload, timeout)
            except VLMError as exc:
                err = VLMTransportError(
                    self._redact(str(exc)),
                    code=exc.code or "network_error",
                    retryable=bool(exc.retryable),
                    status=getattr(exc, "status", None),
                )
            except Exception as exc:
                msg = self._redact(f"{type(exc).__name__}: {exc}")
                err = VLMTransportError(
                    f"VLM transport error: {msg}", code="network_error", retryable=True
                )
            else:
                status = int(status)
                body = body or ""
                if 200 <= status < 300:
                    return status, body, attempt, model, attempted, failures
                code, retryable = classify_http_status(status)
                snippet = self._redact_body(body, imgs)
                err = VLMHTTPError(
                    f"VLM HTTP {status} ({code}): {snippet}",
                    code=code,
                    retryable=retryable,
                    status=status,
                )

            failures.append(
                {
                    "model": model,
                    "attempt": attempt,
                    "status": err.status,
                    "code": err.code,
                    "retryable": bool(err.retryable),
                }
            )
            if not err.retryable:
                # 非瞬态错误（401/403/400/非重试传输错误）：立即终止，绝不跨模型掩盖。
                break
            if attempt >= max_attempts:
                break
            next_model = chain[min(attempt, len(chain) - 1)]
            if next_model != model:
                self.logger.warning(
                    "vlm_model_fallback from=%s to=%s status=%s code=%s attempt=%d/%d",
                    model,
                    next_model,
                    err.status,
                    err.code,
                    attempt,
                    max_attempts,
                )
            elif err.code in ("timeout", "network_error"):
                self.logger.warning(
                    "vlm_transport_retry attempt=%d/%d model=%s code=%s",
                    attempt,
                    max_attempts,
                    model,
                    err.code,
                )
            else:
                self.logger.warning(
                    "vlm_http_retry attempt=%d/%d model=%s status=%s code=%s",
                    attempt,
                    max_attempts,
                    model,
                    err.status,
                    err.code,
                )
            self._backoff(attempt)

        if err is None:  # pragma: no cover - max_attempts >= 1 always yields an error here
            raise VLMError("VLM request failed without a response")
        # 诚实报错：错误里带上去重脱敏的尝试链与每个失败模型的错误码/状态码（无正文）。
        if len(attempted) > 1 or len(failures) > 1:
            failure_summary = ", ".join(
                f"{f['model']}={f['status'] if f['status'] is not None else f['code']}({f['code']})"
                for f in failures
            )
            err.args = (
                f"{err} (model_attempted_chain={list(attempted)}; failures: {failure_summary})",
            )
        err.details.update(
            {
                "model_attempted_chain": list(attempted),
                "model_failures": [dict(f) for f in failures],
                "model_used": None,
                "attempts": len(failures),
            }
        )
        raise err

    # -- provider hooks -----------------------------------------------------
    def _headers(self) -> dict[str, str]:  # pragma: no cover - overridden
        raise NotImplementedError

    def _endpoint_url(self, model: str | None = None) -> str:  # pragma: no cover - overridden
        raise NotImplementedError

    def _build_payload(
        self,
        images: Sequence[VLMImage],
        text: str,
        *,
        max_output_tokens: int | None,
        temperature: float | None,
        model: str | None = None,
    ) -> dict[str, Any]:  # pragma: no cover - overridden
        raise NotImplementedError

    def _parse_envelope(self, body: str) -> tuple[str, dict[str, Any], str | None]:  # pragma: no cover
        raise NotImplementedError

    # -- main API -----------------------------------------------------------
    def recognize(
        self,
        images: "VLMImage | Sequence[VLMImage]",
        *,
        text: str = "",
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ) -> VLMResult:
        self._validate_ready()
        imgs = self._coerce_images(images)
        user_text = str(text or "").strip()
        if len(user_text) > MAX_USER_TEXT_CHARS:
            user_text = user_text[:MAX_USER_TEXT_CHARS]

        headers = self._headers()
        redacted = redact_headers(headers)

        status, body, attempts, model_used, attempted_chain, failures = self._request_with_retry(
            imgs,
            user_text,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
        )
        failure_summary = [
            f"{f['model']}={f['status'] if f['status'] is not None else f['code']}({f['code']})"
            for f in failures
        ]
        self.logger.info(
            "vlm_response status=%s bytes=%d attempts=%d model_used=%s "
            "model_attempted_chain=%s model_failures=%s",
            status,
            len(body),
            attempts,
            model_used,
            attempted_chain,
            failure_summary,
        )
        raw_text, usage, finish_reason = self._parse_envelope(body)
        if not raw_text.strip():
            raise VLMResponseError("VLM response contained no text content")

        try:
            value, repair_attempts, repairs = parse_json_strict(raw_text)
        except JSONParseError as exc:
            msg = self._redact(str(exc))
            self.logger.warning(
                "vlm_json parse_ok=false model=%s json_repair_attempts=%d repairs=%s error=%s",
                model_used,
                exc.json_repair_attempts,
                exc.repairs,
                msg,
            )
            raise VLMResponseError(
                f"VLM response is not valid JSON even after {exc.json_repair_attempts} repair(s): {msg}",
                details={
                    "json_repair_attempts": exc.json_repair_attempts,
                    "repairs": list(exc.repairs),
                    "model_used": model_used,
                    "model_attempted_chain": list(attempted_chain),
                },
            ) from None

        check = check_vlm_output(
            value,
            confidence_threshold=confidence_threshold,
            expected_image_ids=[img.image_id for img in imgs],
        )
        self.logger.info(
            "vlm_contract status=%s blocks_codegen=%s violations=%d errors=%d "
            "questions=%d json_repair_attempts=%d model_used=%s",
            check.status,
            check.blocks_codegen,
            len(check.contract_violations),
            len(check.errors),
            len(check.clarification_questions),
            repair_attempts,
            model_used,
        )
        return VLMResult(
            provider=self.provider_name,
            model=model_used,
            model_used=model_used,
            model_attempted_chain=list(attempted_chain),
            model_failures=[dict(f) for f in failures],
            real_vlm_connected=self.real_vlm_connected,
            status=check.status,
            blocks_codegen=check.blocks_codegen,
            spec=check.spec,
            output_check=check,
            raw_text=raw_text,
            json_repair_attempts=repair_attempts,
            repairs_applied=list(repairs),
            attempts=attempts,
            usage=dict(usage or {}),
            redacted_headers=redacted,
            finish_reason=finish_reason,
            prompt_version=VLM_PROMPT_VERSION,
        )


# ---------------------------------------------------------------------------
# Gemini adapter（free tier first；native inlineData）
# ---------------------------------------------------------------------------
class GeminiVLMClient(_BaseVLMClient):
    """Gemini ``generateContent`` 适配器：原生 ``inlineData`` base64 图片块。"""

    provider_name = "gemini"

    def _endpoint_url(self, model: str | None = None) -> str:
        m = str(model or self.config.model).strip()
        if m.startswith("models/"):
            m = m[len("models/") :]
        base = (self.config.base_url or DEFAULT_GEMINI_BASE_URL).rstrip("/")
        return f"{base}/models/{m}:generateContent"

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.config.user_agent or DEFAULT_USER_AGENT,
            # Key 走请求头，绝不放进 URL（避免被访问日志记录）。
            "x-goog-api-key": self.config.api_key,
        }

    def _build_payload(
        self,
        images: Sequence[VLMImage],
        text: str,
        *,
        max_output_tokens: int | None,
        temperature: float | None,
        model: str | None = None,
    ) -> dict[str, Any]:
        parts: list[dict[str, Any]] = []
        for img in images:
            parts.append({"text": f"image_id={img.image_id} view_type={img.view_type}"})
            parts.append(
                {"inlineData": {"mimeType": img.mime_type, "data": img.to_base64()}}
            )
        if text:
            parts.append(
                {"text": f"用户补充文字（仅作参考，数值仍须有图片证据与置信度）：{text}"}
            )
        parts.append({"text": "请只输出一个 PartSpec v2.0 JSON 对象。"})
        max_tokens = self.config.max_output_tokens if max_output_tokens is None else int(max_output_tokens)
        return {
            "systemInstruction": {"parts": [{"text": VLM_SYSTEM_INSTRUCTION}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": self.config.temperature if temperature is None else float(temperature),
                "maxOutputTokens": max_tokens,
                "responseMimeType": "application/json",
            },
        }

    def _parse_envelope(self, body: str) -> tuple[str, dict[str, Any], str | None]:
        try:
            env = json.loads(body)
        except Exception as exc:
            raise VLMResponseError(
                f"VLM response envelope is not JSON: {self._redact(str(exc))}"
            ) from None
        if not isinstance(env, dict):
            raise VLMResponseError("VLM response envelope must be a JSON object")
        fb = env.get("promptFeedback")
        if isinstance(fb, dict) and fb.get("blockReason"):
            raise VLMContentBlockedError(
                f"VLM request blocked by provider safety filter: blockReason={fb.get('blockReason')}",
                details={"block_reason": str(fb.get("blockReason"))},
            )
        candidates = env.get("candidates")
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            raise VLMResponseError("VLM response missing candidates[0]")
        cand = candidates[0]
        finish = cand.get("finishReason")
        if finish in _BLOCKED_GEMINI_FINISH_REASONS:
            raise VLMContentBlockedError(
                f"VLM response blocked by provider safety filter (finishReason={finish})",
                details={"finish_reason": str(finish)},
            )
        content = cand.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        pieces: list[str] = []
        if isinstance(parts, list):
            for part in parts:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    pieces.append(part["text"])
        usage = env.get("usageMetadata")
        return "".join(pieces), (usage if isinstance(usage, dict) else {}), (
            str(finish) if finish is not None else None
        )


# ---------------------------------------------------------------------------
# OpenAI-compatible adapter（image_url data URI fallback）
# ---------------------------------------------------------------------------
class OpenAICompatVLMClient(_BaseVLMClient):
    """OpenAI-compatible ``/chat/completions`` 适配器：``image_url`` data URI。"""

    provider_name = "openai_compatible"

    def _endpoint_url(self, model: str | None = None) -> str:
        base = (self.config.base_url or DEFAULT_OPENAI_BASE_URL).rstrip("/")
        return f"{base}/chat/completions"

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": self.config.user_agent or DEFAULT_USER_AGENT,
            "Authorization": f"Bearer {self.config.api_key}",
        }

    def _build_payload(
        self,
        images: Sequence[VLMImage],
        text: str,
        *,
        max_output_tokens: int | None,
        temperature: float | None,
        model: str | None = None,
    ) -> dict[str, Any]:
        content: list[dict[str, Any]] = []
        for img in images:
            content.append({"type": "text", "text": f"image_id={img.image_id} view_type={img.view_type}"})
            content.append({"type": "image_url", "image_url": {"url": img.to_data_uri()}})
        if text:
            content.append(
                {"type": "text", "text": f"用户补充文字（仅作参考，数值仍须有图片证据与置信度）：{text}"}
            )
        content.append({"type": "text", "text": "请只输出一个 PartSpec v2.0 JSON 对象。"})
        max_tokens = self.config.max_output_tokens if max_output_tokens is None else int(max_output_tokens)
        return {
            "model": model or self.config.model,
            "messages": [
                {"role": "system", "content": VLM_SYSTEM_INSTRUCTION},
                {"role": "user", "content": content},
            ],
            "temperature": self.config.temperature if temperature is None else float(temperature),
            "max_tokens": max_tokens,
        }

    def _parse_envelope(self, body: str) -> tuple[str, dict[str, Any], str | None]:
        try:
            env = json.loads(body)
        except Exception as exc:
            raise VLMResponseError(
                f"VLM response envelope is not JSON: {self._redact(str(exc))}"
            ) from None
        if not isinstance(env, dict):
            raise VLMResponseError("VLM response envelope must be a JSON object")
        choices = env.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise VLMResponseError("VLM response missing choices[0]")
        choice = choices[0]
        msg = choice.get("message")
        finish = choice.get("finish_reason")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            pieces = [
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ]
            text = "".join(pieces)
        else:
            text = ""
        refusal = msg.get("refusal") if isinstance(msg, dict) else None
        if not text and (finish == "content_filter" or refusal):
            raise VLMContentBlockedError(
                f"VLM response blocked by provider safety filter (finish_reason={finish!r})",
                details={"finish_reason": str(finish), "refusal": bool(refusal)},
            )
        usage = env.get("usage")
        return text, (usage if isinstance(usage, dict) else {}), (
            str(finish) if finish is not None else None
        )


# ---------------------------------------------------------------------------
# Default Gemini Live provider（仅本地 GEMINI_API_KEY；Key 绝不外泄）
# ---------------------------------------------------------------------------
class GeminiVLMProvider:
    """``LiveVLMAdapter`` 的默认 Gemini provider（由本地 ``GEMINI_API_KEY`` 驱动）。

    * 仅在存在本地 Gemini Key（``GEMINI_API_KEY`` / ``AIS_VLM_API_KEY``）时由
      ``build_gemini_vlm_provider`` 构造；无 Key 时返回 ``None``，调用方必须 fail-closed。
    * Key 只保存在底层 ``GeminiVLMClient.config``（``repr`` / ``safe_dict`` 均不含 Key），
      请求时通过 ``x-goog-api-key`` 头发送；绝不出现在日志、审计 JSON 或返回值中。
    * 每次调用接收 ``VLMProviderRequest``（v2-v4 系统提示词 + user 文本 + 同图字节），
      返回 Gemini 原始文本，后续 JSON 解析 / 合同门禁 / 语义门禁 / 唯一 1 轮修复 /
      审计留痕全部由 ``LiveVLMAdapter`` 负责。
    """

    provider_name = "gemini"

    def __init__(self, client: "GeminiVLMClient") -> None:
        if not isinstance(client, GeminiVLMClient):
            raise TypeError("GeminiVLMProvider requires a GeminiVLMClient")
        if not client.real_vlm_connected:
            raise VLMNotConfiguredError(
                provider="gemini",
                reason="Gemini client is not connected (missing GEMINI_API_KEY or model)",
            )
        self._client = client
        self.config = client.config
        self.model_name = client.config.model
        self.temperature = client.config.temperature

    @property
    def api_key(self) -> str:
        """Exposed only so ``LiveVLMAdapter`` can register it for redaction."""
        return str(self.config.api_key or "")

    def _build_payload(self, request: VLMProviderRequest) -> dict[str, Any]:
        parts: list[dict[str, Any]] = []
        meta = request.image_payload if isinstance(request.image_payload, Mapping) else {}
        mime = (
            str(meta.get("mime_type") or meta.get("content_type") or "image/png")
            .split(";")[0]
            .strip()
            .lower()
        )
        if mime not in ALLOWED_IMAGE_MIME_TYPES:
            mime = "image/png"
        if request.image_bytes is not None:
            parts.append(
                {"text": f"image_id={request.image_id} view_type=dimensioned_photo"}
            )
            parts.append(
                {
                    "inlineData": {
                        "mimeType": mime,
                        "data": base64.b64encode(bytes(request.image_bytes)).decode("ascii"),
                    }
                }
            )
        user_text = ""
        for m in request.messages:
            if isinstance(m, Mapping) and str(m.get("role") or "") == "user":
                txt = m.get("content")
                if isinstance(txt, str) and txt:
                    user_text = txt
        if not user_text:
            user_text = (
                f"请识别随本消息提供的工程图/产品照片（image_id={request.image_id}），"
                "只输出一个 PartSpec v2 JSON 对象。"
            )
        if request.image_bytes is None and request.image_url:
            user_text = f"{user_text}\nimage_url={request.image_url}"
        parts.append({"text": user_text})
        return {
            "systemInstruction": {"parts": [{"text": request.system_instruction}]},
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": float(request.temperature),
                "maxOutputTokens": int(self.config.max_output_tokens),
                "responseMimeType": "application/json",
            },
        }

    def __call__(self, request: VLMProviderRequest) -> VLMProviderResponse:
        client = self._client
        cfg = self.config
        chain = cfg.model_chain or (cfg.model,)
        max_attempts = 1 + int(cfg.max_retries)
        failures: list[str] = []
        last_error = "unknown Gemini error"
        for attempt in range(1, max_attempts + 1):
            model = chain[min(attempt - 1, len(chain) - 1)]
            url = client._endpoint_url(model)
            headers = client._headers()
            payload = self._build_payload(request)
            try:
                status, body = client._transport(url, headers, payload, cfg.timeout)
            except Exception as exc:
                last_error = client._redact(f"{type(exc).__name__}: {exc}")
                failures.append(f"{model}=transport_error({type(exc).__name__})")
                if attempt < max_attempts and cfg.retry_backoff_seconds > 0:
                    time.sleep(cfg.retry_backoff_seconds * (2 ** (attempt - 1)))
                continue
            status_i = int(status)
            if 200 <= status_i < 300:
                raw_text, usage, finish_reason = client._parse_envelope(body or "")
                if not isinstance(raw_text, str) or not raw_text.strip():
                    raise VLMResponseError("Gemini response contained no text content")
                return VLMProviderResponse(
                    raw_output=raw_text,
                    model_name=model,
                    finish_reason=finish_reason,
                    usage=dict(usage or {}),
                )
            code, retryable = classify_http_status(status_i)
            snippet = client._redact(str(body or "")[:300])
            last_error = f"Gemini HTTP {status_i} ({code}): {snippet}"
            failures.append(f"{model}={status_i}({code})")
            if not retryable or attempt >= max_attempts:
                break
            if cfg.retry_backoff_seconds > 0:
                time.sleep(cfg.retry_backoff_seconds * (2 ** (attempt - 1)))
        raise VLMResponseError(
            client._redact(
                f"Gemini provider request failed: {last_error}"
                + (f"; attempts: {', '.join(failures)}" if failures else "")
            )
        )


# ---------------------------------------------------------------------------
# Unavailable client（无 Key 诚实状态）
# ---------------------------------------------------------------------------
class UnavailableVLMClient:
    """未配置任何 VLM 凭据时的显式占位（``real_vlm_connected=False``，绝不假装连通）。

    - ``describe()`` 明示 ``real_vlm_connected: False`` 与原因；
    - ``recognize()`` 直接抛 ``VLMNotConfiguredError``（消息含 ``real_vlm_connected=false``），
      **零网络请求**。
    """

    provider_name = "none"
    real_vlm_connected = False

    def __init__(self, config: VLMConfig | None = None, *, reason: str | None = None) -> None:
        self.config = config or VLMConfig(provider="none")
        self.provider = "none"
        self.call_count = 0
        self.reason = reason or (
            "no VLM API key configured; set GEMINI_API_KEY (Gemini free tier, preferred) "
            "or AIS_VLM_PROVIDER=openai_compatible with AIS_VLM_API_KEY"
        )

    def describe(self) -> dict[str, Any]:
        return {
            "provider": "none",
            "requested_provider": self.config.provider,
            "model": self.config.model,
            "fallback_models": list(self.config.resolved_fallback_models),
            "model_chain": list(self.config.model_chain),
            "base_url": self.config.base_url,
            "real_vlm_connected": False,
            "key_configured": False,
            "status": "not_configured",
            "reason": self.reason,
            "prompt_version": VLM_PROMPT_VERSION,
            "contract_version": VLM_CONTRACT_VERSION,
        }

    def recognize(
        self,
        images: "VLMImage | Sequence[VLMImage] | None" = None,
        *,
        text: str = "",
        confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
    ) -> VLMResult:
        raise VLMNotConfiguredError(
            "VLM provider is not configured (no API key); real_vlm_connected=false; "
            "no request was sent. " + self.reason,
            provider=self.config.provider,
            reason=self.reason,
        )


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------
def build_vlm_client(
    *,
    config: VLMConfig | None = None,
    env: Mapping[str, str] | None = None,
    transport: VLMTransport | None = None,
    secrets: Iterable[str] = (),
    logger: logging.Logger | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> VLMProvider:
    """按配置/环境变量构建 VLM 客户端；无 Key 时返回 ``UnavailableVLMClient``。

    选择顺序（``AIS_VLM_PROVIDER`` 未指定或为 ``auto`` 时）：Gemini 免费线优先
    （有 ``GEMINI_API_KEY``/``AIS_VLM_API_KEY``）→ OpenAI-compatible 备用 →
    都没有则显式未连通（``real_vlm_connected=False``）。**不读取 ``MEGASEEK_API_KEY``**。
    """
    cfg = config if config is not None else VLMConfig.from_env(env)
    if cfg.provider == "auto":
        if cfg.api_key:
            cfg = replace(
                cfg,
                provider="gemini"
                if (not cfg.base_url or "googleapis.com" in cfg.base_url)
                else "openai_compatible",
            )
    if cfg.provider == "gemini":
        if not cfg.api_key or not cfg.model:
            return UnavailableVLMClient(
                cfg,
                reason=(
                    "Gemini provider selected but GEMINI_API_KEY (or AIS_VLM_API_KEY) "
                    "or model is missing"
                ),
            )
        if not cfg.base_url:
            cfg = replace(cfg, base_url=DEFAULT_GEMINI_BASE_URL)
        return GeminiVLMClient(
            cfg, transport=transport, secrets=secrets, logger=logger, sleep_fn=sleep_fn
        )
    if cfg.provider == "openai_compatible":
        if not cfg.api_key or not cfg.model:
            return UnavailableVLMClient(
                cfg,
                reason=(
                    "OpenAI-compatible provider selected but AIS_VLM_API_KEY "
                    "(or AIS_VLM_OPENAI_API_KEY/OPENAI_API_KEY) or model is missing"
                ),
            )
        if not cfg.base_url:
            cfg = replace(cfg, base_url=DEFAULT_OPENAI_BASE_URL)
        return OpenAICompatVLMClient(
            cfg, transport=transport, secrets=secrets, logger=logger, sleep_fn=sleep_fn
        )
    if cfg.provider == "none":
        return UnavailableVLMClient(
            cfg,
            reason=(
                "no VLM API key configured; set GEMINI_API_KEY (Gemini free tier, preferred) "
                "or AIS_VLM_PROVIDER=openai_compatible with AIS_VLM_API_KEY"
            ),
        )
    return UnavailableVLMClient(cfg, reason=f"unsupported VLM provider {cfg.provider!r}")


def build_gemini_vlm_provider(
    *,
    env: Mapping[str, str] | None = None,
    client: VLMProvider | None = None,
    transport: VLMTransport | None = None,
) -> GeminiVLMProvider | None:
    """Build the default Gemini ``LiveVLMAdapter`` provider iff a local key exists.

    Reads only ``GEMINI_API_KEY`` (or ``AIS_VLM_API_KEY``) through
    ``VLMConfig.from_env``; never reads ``MEGASEEK_API_KEY``. Returns ``None``
    when no Gemini key/provider is configured so callers can fail closed (503
    ``LIVE_VLM_NOT_CONFIGURED``) without any HTTP request.
    """
    if client is None:
        client = build_vlm_client(env=env, transport=transport)
    if not isinstance(client, GeminiVLMClient):
        return None
    if not client.real_vlm_connected:
        return None
    return GeminiVLMProvider(client)
