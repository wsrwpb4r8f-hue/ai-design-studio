# C1 语音输入评估（Web Speech API 浏览器端 vs 本地 Whisper）

> **状态（2027-01-02）**：**只读评估文档 + 只读能力契约，未接入任何语音后端。**
> API 契约字段固定为 `voice.backend_connected=false`、`voice.browser_web_speech_api_eval_only=true`；
> 本轮**不调用任何云端语音 API、不接受音频上传、不转写任何音频、不新增依赖**。

## 1. 结论（TL;DR）

- 现阶段**不把语音作为可用输入通道**：没有 `/api/v2/intake/voice*` 端点，`GET /api/v2/intake/capabilities` 的 `voice` 段如实声明未接入。
- **浏览器 Web Speech API 只作候选评估，不写进产品实现**：主流浏览器的默认识别模式依赖浏览器厂商的云端语音服务，与"本地优先、零外呼、零 Key"的边界冲突，且浏览器兼容性与离线能力差异大、无法在无头 E2E 中稳定验证。
- 未来若要做语音，优先**本地 Whisper 系（faster-whisper / whisper.cpp）**，并且必须先满足 §4 的全部门槛、经用户逐项批准后才把 `backend_connected` 改为 `true`。

## 2. 浏览器 Web Speech API 评估

### 2.1 接口与兼容性
- 接口是 `SpeechRecognition` / 带前缀的 `webkitSpeechRecognition`（Chromium 系），属于**客户端浏览器 API**，不是服务端能力；仓库现有 Web UI 是纯本地静态页面，无任何语音代码。
- 兼容性差异大，**必须以目标浏览器版本实测为准**，不能假设存在：
  - 桌面 Chrome / Edge 与 Android Chrome 历史上提供 `webkitSpeechRecognition`；
  - Safari 支持情况受限（部分版本需要用户手势触发、结果行为不同）；
  - Firefox 默认不提供 `SpeechRecognition`；
  - App 内嵌 WebView（包括手机的 Pickle App 内置网页）**不保证**暴露该接口。
- 因此任何前端实现都必须先用 `typeof window.SpeechRecognition === 'function' || typeof window.webkitSpeechRecognition === 'function'` 做运行时能力探测，探测失败就彻底隐藏入口，而不是报错或假装支持。

### 2.2 离线限制
- Chromium 系 Web Speech API 的传统识别模式需要联网，并且**音频由浏览器发往浏览器厂商的语音服务**；页面与本地服务端都无法拦截、审计或撤回这段外发。
- 部分较新版本浏览器提供 on-device 识别模式，但语言覆盖、设备要求、企业策略开关、是否需要下载语言包都不统一，**不能当作通用离线前提**。
- 结论：Web Speech API **不满足**"离线可用 + 零外呼"的硬约束，最多只能作为"用户明确知晓并逐次同意"的客户端临时输入方式。

### 2.3 隐私 / 外呼边界
- 需要麦克风权限；页面必须处于安全上下文（HTTPS 或 localhost）。
- 音频去向由浏览器及其厂商决定，超出本项目"上传字节只在内存处理、不落盘、不联网"的边界；不能写入本仓库的任何隐私声明。
- 无头 Chromium E2E 测试环境没有麦克风，该能力**无法纳入现有自动化验收**（`scripts/verify_*_e2e.py` 全部离线运行）。

## 3. 当前已实现的服务端边界（可直接验证）

`GET /api/v2/intake/capabilities` → `voice` 段固定包含：

| 字段 | 值 | 含义 |
| --- | --- | --- |
| `backend_connected` | `false` | 没有任何语音后端接线 |
| `browser_web_speech_api_eval_only` | `true` | Web Speech API 仅出现在本评估文档里 |
| `cloud_speech_api_called` | `false` | 零云端语音 API 调用 |
| `audio_upload_supported` | `false` | 不接受音频上传 |
| `speech_endpoints_mounted` | `false` | 未挂载任何 `/voice` 路由（OpenAPI 可查） |
| `local_whisper_installed` | 运行时探测值 | 只做 `importlib.util.find_spec` / `shutil.which` 只读探测 |
| `local_whisper_ready` | `false` | 即使本机碰巧装了运行时也未接线 |
| `reasons` | `["voice_backend_not_implemented", "voice_eval_document_only", …]` | 机器可读原因 |

实现位于 `ais/intake/voice.py`：不 import 任何语音库、不加载模型权重、不发起任何请求，只用 `find_spec` / `which` 做只读探测。该契约由 `tests/unit/test_c1_multimodal_intake.py` 断言（含"即使探测到运行时 `backend_connected` 也保持 `false`"）。

## 4. 未来接本地 Whisper 的前置条件（逐条均为「未执行 / 待用户批准」）

1. **用户明确批准**：新增 Python 依赖或外部二进制（`faster-whisper` / `whisper.cpp`）与模型权重下载（网络、几十 MB 到 GB 级）；`pyproject.toml` 目前**不包含**任何语音依赖，`license_scan` 也就不会放行未登记依赖。
2. **许可证与合规**：运行时与模型权重许可证必须登记进 `THIRD_PARTY_NOTICES.md` 并通过 `scripts/license_scan.py`；权重文件离线可用且记录 SHA-256。
3. **运行形态**：CPU 可跑的 int8 推理（如 `faster-whisper` 的 CTranslate2 后端）或 `whisper.cpp` 可执行文件；模型权重只从本地受控目录读取，不在请求时联网下载。
4. **接口与限额草案**：`POST /api/v2/intake/voice/transcribe`（仅在接线后才挂载）；音频只在内存中处理、不落盘、不写原始文本进日志；明确单文件字节上限、时长上限（如 ≤ 60 s）、采样率（16 kHz 单声道）。响应只能是"转写文本 + 置信度"。
5. **不越权生成**：转写结果**不得**直接写入 `PartSpec` 数值；必须作为澄清文本回到"用户确认"流程（`clarify` / 澄清问题），以免语音口误变成几何。
6. **离线验收夹具**：在断网环境用真实中文尺寸口述音频夹具（如"长一百毫米，宽六十，四角六个的孔"）统计字错率（CER），把真实数字与失败样例写进文档；没有夹具与实测数字之前不宣称"支持语音输入"。
7. **能力契约切换**：只有 1–6 全部完成并通过评审后，才把 `voice.backend_connected` 改为 `true` 并挂载路由；在那之前保持 `false`。

## 5. 复现 / 检查

- `GET /api/v2/intake/capabilities` 查看 `voice` 段；
- `python -m pytest tests/unit/test_c1_multimodal_intake.py -q` 验证契约字段、无 `/voice` 路由、零外部调用。
