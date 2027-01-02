"""Voice input: read-only capability contract (C1 evaluation only — no voice backend is wired).

Nothing here records, uploads, transcribes or sends audio anywhere.  The contract
exists so the API reports the honest truth (``backend_connected=false``,
``browser_web_speech_api_eval_only=true``) and so future work (local Whisper)
has a place to declare its real status instead of pretending.
"""

from __future__ import annotations

import importlib.util
import shutil
from typing import Any

VOICE_EVAL_DOC_REL_PATH = "docs/C1_VOICE_INPUT_EVAL.md"
VOICE_CONTRACT_VERSION = "c1-voice-contract-v1"

REASON_BACKEND_NOT_IMPLEMENTED = "voice_backend_not_implemented"
REASON_EVAL_DOC_ONLY = "voice_eval_document_only"


def _spec_exists(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except Exception:
        return False


def probe_voice_runtimes() -> dict[str, bool]:
    """Read-only probe for local speech-to-text runtimes (never imports heavy modules/weights)."""
    cli_candidates = ("whisper-cli", "whisper-cpp", "whisper-cpp-main")
    return {
        "whisper_module": _spec_exists("whisper"),
        "faster_whisper_module": _spec_exists("faster_whisper"),
        "whisper_cpp_cli": any(shutil.which(name) is not None for name in cli_candidates),
    }


def voice_capability_contract() -> dict[str, Any]:
    runtimes = probe_voice_runtimes()
    local_installed = any(runtimes.values())
    reasons = [REASON_BACKEND_NOT_IMPLEMENTED, REASON_EVAL_DOC_ONLY]
    if not local_installed:
        reasons.append("local_whisper_not_installed")
    return {
        "contract_version": VOICE_CONTRACT_VERSION,
        "backend_connected": False,
        "browser_web_speech_api_eval_only": True,
        "cloud_speech_api_called": False,
        "audio_upload_supported": False,
        "speech_endpoints_mounted": False,
        "local_whisper_installed": bool(local_installed),
        "local_whisper_ready": False,
        "detected_local_runtimes": runtimes,
        "supported_now": [],
        "not_supported": [
            "audio_upload_and_transcription",
            "browser_speech_recognition_capture",
            "voice_to_part_spec",
            "voice_clarification_answers",
        ],
        "evaluation_doc": VOICE_EVAL_DOC_REL_PATH,
        "web_speech_api": {
            "evaluated": True,
            "implemented": False,
            "requires_browser_client_side_capture": True,
            "network_free": False,
            "cloud_dependency_risk": True,
        },
        "local_whisper_prerequisites": [
            "用户明确同意安装/启用本地语音模型（会引入新依赖与模型权重下载）",
            "离线权重文件本地可用且完成许可证/体积审查",
            "上传音频的大小/时长上限与内存-only 处理策略",
            "明确的历史审计与隐私说明（音频不落盘、不进入日志）",
        ],
        "reasons": reasons,
        "notes": [
            "语音输入当前仅完成评估文档与只读能力契约：未接入任何云端语音 API，也未在本机转写任何音频。",
            "浏览器 Web Speech API 仅作为评估对象记录在 docs/C1_VOICE_INPUT_EVAL.md，服务端不提供语音端点。",
            "local_whisper_installed 只表示探测到本机运行时；因为未接线，local_whisper_ready 恒为 false。",
        ],
    }


__all__ = [
    "REASON_BACKEND_NOT_IMPLEMENTED",
    "REASON_EVAL_DOC_ONLY",
    "VOICE_CONTRACT_VERSION",
    "VOICE_EVAL_DOC_REL_PATH",
    "probe_voice_runtimes",
    "voice_capability_contract",
]
