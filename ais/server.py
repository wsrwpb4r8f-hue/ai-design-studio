"""M4 FastAPI 后端（本地优先，默认仅绑定 127.0.0.1）。

路由（docs/ARCHITECTURE.md §11、Phase 1 M4）：
  GET  /api/health                                          版本/引擎/沙箱 4 要素/双大脑模式/key_configured（不泄露 Key）
  GET  /api/projects                                        项目列表
  POST /api/projects                                        新建项目
  GET  /api/projects/{pid}                                  项目详情（spec、当前版本、版本历史）
  GET  /api/projects/{pid}/versions                         版本列表（含每个版本 meta）
  GET  /api/projects/{pid}/versions/{v}                     单版本只读完整视图（回退查看）
  POST /api/projects/{pid}/generate                         文字 → 单 Agent 闭环
  POST /api/projects/{pid}/confirm                          用户确认追问 / critical ai_default
  POST /api/projects/{pid}/params                           0-LLM 改参重算（非法值进沙箱前 400）
  GET  /api/projects/{pid}/versions/{v}/artifacts/{kind}    白名单产物下载：step/stl/measure/check/repair_log/spec/script/meta
  GET  /api/approvals                                       只读查看待批红线请求（data/audit/approvals.jsonl）
  GET  /api/v2/drawing/contract                             工程图管线契约（默认 replay 零外呼；live 默认授权但需本地 Key，否则 503）
  POST /api/v2/drawing/extract                              上传工程图 → 适配器 → v2 校验 → safe_gate → drawing_to_spec → 3D/澄清
  POST /api/v2/drawing/clarify                              澄清答复 → apply_answers → 真 build123d 3D
  GET  /api/v2/drawing/sessions/{session_id}                读取工程图会话最新结果
  GET  /api/v2/engineering/materials                       材料密度与机械参考库（Phase 2 模块 E MVP）
  POST /api/v2/engineering/analyze                         真实几何工程计算与制造性检查（质量/质心/包络 + FDM/CNC）

安全约束：
  * 默认只绑 ``127.0.0.1``（``ais serve --host`` 可改，但默认不对外暴露）。
  * 零硬编码 Key：Key 只从本地 ``.env`` / 环境变量读取；``/api/health`` 只给
    ``key_configured`` 布尔值与 ``safe_dict()``（不含 api_key）。
  * 产物下载严格白名单（``ProjectStore.ARTIFACT_FILES``）+ 版本目录边界校验，
    路径穿越一律 400/404。
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ais import __version__
from ais.api_advanced_d7 import build_advanced_d7_router
from ais.api_bridge import build_bridge_router
from ais.api_connector import build_connector_router
from ais.api_docs_gen import build_docs_gen_router
from ais.api_drawing import DrawingSessionStore, build_drawing_router
from ais.api_export_d3 import build_export_d3_router
from ais.api_export_formats import build_export_formats_router
from ais.api_engineering import build_engineering_router
from ais.api_export import build_export_router
from ais.api_engines import build_engines_router
from ais.api_multimodal import build_multimodal_router
from ais.api_phase3 import build_phase3_router
from ais.api_prompt_eng import build_prompt_eng_router
from ais.api_projects import build_projects_router
from ais.api_render import build_render_router
from ais.api_templates import build_templates_router
from ais.api_variants import VariantManager, build_variants_router
from ais.config import Settings, load_settings
from ais.engines.build123d_adapter import ENGINE_AVAILABLE, ENGINE_VERSION
from ais.llm.client import LLMClient, LLMConfig
from ais.llm.prompts import PROMPT_VERSION, prompt_hashes
from ais.pipeline import (
    AgentConfigError,
    AgentError,
    AgentLLMContractError,
    AgentStateError,
    LLMBudgetExceeded,
    SingleAgentOrchestrator,
)
from ais.pipeline.drawing_intake import DrawingIntakeAdapter, live_vlm_env_switch
from ais.sandbox import SandboxConfig, get_backend
from ais.spec import SpecEditError
from ais.spec.schema import validator_backend
from ais.storage import ProjectStore

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000

# Web modeling routes spawn build123d/OCP inside the sandbox child, which needs
# far more than the library default of 64 processes/threads per UID (RLIMIT_NPROC
# is counted per-UID, so a running desktop/browser eats into a 64 cap and the
# build fails or silently runs into the wall-clock timeout).
WEB_SANDBOX_NPROC = 4096
WEB_SANDBOX_NPROC_MIN_WARN = 512

WEB_DIR = Path(__file__).resolve().parent / "web"

_SAFE_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_\-]{0,63}$")

_MEDIA_TYPES = {
    "step": "model/step",
    "stl": "model/stl",
    "measure": "application/json",
    "check": "application/json",
    "repair_log": "application/json",
    "spec": "application/json",
    "meta": "application/json",
    "script": "text/plain; charset=utf-8",
}


def _pkg_version(name: str) -> str:
    try:
        mod = importlib.import_module(name)
        return str(getattr(mod, "__version__", "installed"))
    except Exception:
        return "not installed"


def _error(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    detail: dict[str, Any] = {"code": code, "message": message}
    detail.update(extra)
    return HTTPException(status_code=status, detail=detail)


class ProjectCreate(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    project_id: str | None = None


class GenerateIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class ConfirmIn(BaseModel):
    answers: dict[str, Any] = Field(default_factory=dict)
    generate: bool = True


class ParamsIn(BaseModel):
    edits: dict[str, Any] = Field(default_factory=dict)


def create_app(
    *,
    data_dir: str | Path | None = None,
    settings: Settings | None = None,
    store: ProjectStore | None = None,
    client: LLMClient | None = None,
    llm_config: LLMConfig | None = None,
    sandbox_config: SandboxConfig | None = None,
    enable_live_vlm: bool | None = None,
    vlm_provider: Any | None = None,
    vlm_client: Any | None = None,
    live_vlm_model_name: str = "injected-provider",
    live_vlm_temperature: float = 0.0,
    live_vlm_audit_dir: str | Path | None = None,
    drawing_adapter: DrawingIntakeAdapter | None = None,
) -> FastAPI:
    """Build the FastAPI app. All collaborators can be injected (tests use a MockLLM client).

    ``enable_live_vlm`` controls the drawing pipeline's live VLM mode.  It
    defaults to True (live VLM is enabled on the server); passing
    ``enable_live_vlm=False`` or setting ``AIS_ENABLE_LIVE_VLM=0/false/off``
    switches it off (mode=live fails closed with 403 ``LIVE_VLM_NOT_AUTHORIZED``).
    Even when enabled, mode=live fails closed with 503
    ``LIVE_VLM_NOT_CONFIGURED`` unless a local VLM key (``GEMINI_API_KEY``) or an
    injected ``vlm_provider``/``vlm_client`` is configured; it never falls back
    to replay/mock.  The default request mode stays ``replay`` (zero external
    calls for replay/mock).
    """
    env_switch = live_vlm_env_switch()
    if enable_live_vlm is None:
        resolved_enable_live_vlm = True if env_switch is None else bool(env_switch)
    else:
        resolved_enable_live_vlm = bool(enable_live_vlm)
        if env_switch is False:  # AIS_ENABLE_LIVE_VLM=0/false/off is a hard kill switch
            resolved_enable_live_vlm = False
    settings = settings or load_settings()
    if data_dir is not None:
        settings.data_dir = Path(data_dir)
    if llm_config is not None:
        settings.llm = llm_config
    if sandbox_config is not None:
        settings.sandbox = sandbox_config
    store = store or ProjectStore(settings.data_dir)
    client = client if client is not None else LLMClient(settings.llm)
    sb_cfg = settings.sandbox
    if sandbox_config is None:
        # Raise only the web app's sandbox config; SandboxConfig() global
        # default (64) is deliberately left untouched for CLI/library callers.
        sb_cfg = replace(sb_cfg, nproc=max(int(sb_cfg.nproc), WEB_SANDBOX_NPROC))
        settings.sandbox = sb_cfg
    if int(sb_cfg.nproc) < WEB_SANDBOX_NPROC_MIN_WARN:
        logging.getLogger(__name__).warning(
            "web sandbox nproc=%s < %s: build123d/OCP thread creation may fail or hit "
            "the wall-clock timeout; set AIS_SANDBOX_NPROC=4096 or omit the sandbox_config override",
            sb_cfg.nproc,
            WEB_SANDBOX_NPROC_MIN_WARN,
        )

    app = FastAPI(
        title="AI Design Studio",
        version=__version__,
        description="Local-first AI CAD studio — PartSpec → build123d → sandbox → C1–C5 self-check (Phase 1 M3+M4)",
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.settings = settings
    app.state.store = store
    app.state.client = client
    app.state.sandbox_config = sb_cfg
    app.state.variant_manager = VariantManager(Path(settings.data_dir) / "variants", sandbox_config=sb_cfg)
    if drawing_adapter is not None:
        drawing_adapter_instance = drawing_adapter
    else:
        drawing_adapter_instance = DrawingIntakeAdapter(
            enable_live_vlm=resolved_enable_live_vlm,
            vlm_provider=vlm_provider,
            vlm_client=vlm_client,
            live_model_name=live_vlm_model_name,
            live_temperature=live_vlm_temperature,
            live_audit_dir=live_vlm_audit_dir,
        )
    app.state.drawing_enable_live_vlm = bool(drawing_adapter_instance.live_opt_in())
    app.state.drawing_enable_live_vlm_default = bool(resolved_enable_live_vlm)
    app.state.drawing_adapter = drawing_adapter_instance
    app.state.drawing_store = DrawingSessionStore()
    app.include_router(build_drawing_router())
    app.include_router(build_engineering_router())
    app.include_router(build_variants_router())
    # C2 文件格式补齐: OBJ / 3MF / IGES / DXF 真导出 + 格式清单（零外呼）
    app.include_router(build_export_formats_router())
    # Phase 3: assembly interference + 2D drawing SVG + BOM
    app.include_router(build_phase3_router())
    # Phase 4 第一棒: SolidWorks / AutoCAD bridge (probe + dry-run plan; execute fail-closed)
    app.include_router(build_bridge_router())
    # 选项 B 第二棒: GLB (glTF 2.0 binary) export
    app.include_router(build_export_router())
    # 选项 B 第三棒: 常见零件模板库 + 工程规则知识库(只读)
    app.include_router(build_templates_router())
    # 选项 B 第四棒: 动画 / 渲染 / Blender 导出框架(dry-run)
    app.include_router(build_render_router())
    # C1 多模态输入补齐: PDF 工程图 / 多视图 / 手绘草图 / 语音能力声明（零外呼）
    app.include_router(build_multimodal_router())
    # C5 多引擎: OpenSCAD / CadQuery 能力契约与隔离执行（默认 fail-closed）
    app.include_router(build_engines_router())
    # C6 项目 / 版本工作台: 不可变快照、分支、diff、安全回退（本地 JSON，零外呼）
    app.include_router(build_projects_router())
    # C7 本地连接器 ↔ 云端任务: 回环 HMAC-SHA256 签名链路（默认禁用、零真实云 / CAD）
    app.include_router(build_connector_router())
    # D2 提示词工程: 优化对比 / 18 条矛盾规则 / 路线推荐 / 多轮对话修改（纯规则，零外呼）
    app.include_router(build_prompt_eng_router())
    # D3 导出补齐: SVG/PNG/JPG/PDF 真导出 + 原生工程文件（MP4/.FCStd/.blend 诚实 503）
    app.include_router(build_export_d3_router())
    # D4 工程文档补齐: 剖视图 / 局部放大图 SVG + 装配说明 / 设计说明书 / 加工建议
    app.include_router(build_docs_gen_router())
    # D7 复杂曲面与高级分析: 放样 / 扫掠 / 旋转 / 惯量 / 悬垂 + FEA/CFD/模态/疲劳诚实 503
    app.include_router(build_advanced_d7_router())

    def make_orchestrator() -> SingleAgentOrchestrator:
        return SingleAgentOrchestrator(
            client,
            store,
            sandbox_config=sb_cfg,
            max_repair=settings.max_repair_attempts,
            max_llm_calls=settings.max_llm_calls,
            max_clarify_questions=settings.max_clarify_questions,
        )

    def require_project(pid: str) -> dict[str, Any]:
        if not isinstance(pid, str) or not _SAFE_ID.match(pid):
            raise _error(400, "INVALID_PROJECT_ID", f"invalid project id {pid!r}")
        if not store.project_exists(pid):
            raise _error(404, "PROJECT_NOT_FOUND", f"project {pid} not found")
        return store.load_project(pid)

    # ------------------------------------------------------------------ UI
    if WEB_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        index_path = WEB_DIR / "index.html"
        if not index_path.exists():  # pragma: no cover
            raise _error(404, "WEB_UI_MISSING", "web UI not found")
        return FileResponse(index_path, media_type="text/html; charset=utf-8")

    # -------------------------------------------------------------- health
    @app.get("/api/health")
    def health() -> dict[str, Any]:
        backend = get_backend(sb_cfg)
        sb = backend.describe()
        cfg_summary = client.config.safe_dict() if client is not None else settings.llm.safe_dict()
        return {
            "status": "ok",
            "ais_version": __version__,
            "engine": {
                "name": "build123d",
                "available": ENGINE_AVAILABLE,
                "build123d": ENGINE_VERSION if ENGINE_AVAILABLE else "not installed",
                "nanocct": _pkg_version("nanocct"),
                "trimesh": _pkg_version("trimesh"),
            },
            "sandbox": {
                "sandbox_mode": sb.get("sandbox_mode"),
                "platform": sb.get("platform"),
                "S1_isolation": sb.get("S1_isolation"),
                "S2_network": sb.get("S2_network"),
                "S3_fs_write": sb.get("S3_fs_write"),
                "S4_limits": sb.get("S4_limits"),
                "limitations": sb.get("limitations"),
            },
            "llm": cfg_summary,  # mode/provider/base_url/model/key_configured only — never the key
            "limits": {
                "max_repair_attempts": settings.max_repair_attempts,
                "max_llm_calls": settings.max_llm_calls,
                "max_clarify_questions": settings.max_clarify_questions,
                "max_script_bytes": settings.max_script_bytes,
            },
            "prompt_version": PROMPT_VERSION,
            "prompt_hashes": prompt_hashes(),
            "part_spec_validator": validator_backend(),
            "web_ui": "/",
        }

    # ------------------------------------------------------------ projects
    @app.get("/api/projects")
    def list_projects() -> dict[str, Any]:
        projects = store.list_projects()
        return {"projects": projects, "count": len(projects)}

    @app.post("/api/projects", status_code=201)
    def create_project(payload: ProjectCreate) -> dict[str, Any]:
        title = payload.title.strip()
        if not title:
            raise _error(400, "INVALID_TITLE", "title must not be blank")
        pid = payload.project_id
        if pid is not None and not _SAFE_ID.match(pid):
            raise _error(400, "INVALID_PROJECT_ID", f"invalid project id {pid!r}")
        if pid is not None and store.project_exists(pid):
            raise _error(409, "PROJECT_EXISTS", f"project {pid} already exists")
        meta = store.create_project(title, project_id=pid)
        return {"project": meta}

    @app.get("/api/projects/{pid}")
    def get_project(pid: str) -> dict[str, Any]:
        meta = require_project(pid)
        cur = int(meta.get("current_version", 0))
        current = store.version_view(pid, cur) if cur >= 1 and store.version_exists(pid, cur) else None
        latest = int(meta.get("latest_version", 0))
        latest_view_meta = store.version_meta(pid, latest) if latest >= 1 and store.version_exists(pid, latest) else None
        return {
            "project": meta,
            "spec": store.read_spec(pid),
            "current_version": cur,
            "last_good_version": int(meta.get("last_good_version", 0)),
            "current": current,
            "latest_version_meta": latest_view_meta,
            "versions": store.list_version_meta(pid),
        }

    @app.get("/api/projects/{pid}/versions")
    def list_versions(pid: str) -> dict[str, Any]:
        meta = require_project(pid)
        versions = store.list_version_meta(pid)
        return {
            "project_id": pid,
            "current_version": int(meta.get("current_version", 0)),
            "last_good_version": int(meta.get("last_good_version", 0)),
            "latest_version": int(meta.get("latest_version", 0)),
            "count": len(versions),
            "versions": versions,
        }

    @app.get("/api/projects/{pid}/versions/{version}")
    def get_version(pid: str, version: int) -> dict[str, Any]:
        require_project(pid)
        if version < 1:
            raise _error(400, "INVALID_VERSION", f"invalid version {version}")
        if not store.version_exists(pid, version):
            raise _error(404, "VERSION_NOT_FOUND", f"version v{version} not found in project {pid}")
        return store.version_view(pid, version)

    # ------------------------------------------------------------ generate
    def _run_agent(fn) -> dict[str, Any]:
        try:
            res = fn()
        except LLMBudgetExceeded as exc:
            raise _error(429, "LLM_BUDGET_EXCEEDED", str(exc)) from None
        except AgentConfigError as exc:
            raise _error(400, "LLM_CONFIG_ERROR", str(exc)) from None
        except AgentLLMContractError as exc:
            raise _error(502, "LLM_CONTRACT_ERROR", str(exc)) from None
        except AgentStateError as exc:
            raise _error(400, exc.code, str(exc)) from None
        except SpecEditError as exc:
            raise _error(
                400,
                "INVALID_PARAMETER_EDIT",
                str(exc),
                error_codes=exc.error_codes,
                issues=[i.to_dict() for i in exc.semantic.errors],
            ) from None
        except AgentError as exc:
            raise _error(400, exc.code, str(exc)) from None
        return res.to_dict()

    @app.post("/api/projects/{pid}/generate")
    def generate(pid: str, payload: GenerateIn) -> dict[str, Any]:
        require_project(pid)
        orch = make_orchestrator()
        return _run_agent(lambda: orch.generate(pid, payload.text))

    @app.post("/api/projects/{pid}/confirm")
    def confirm(pid: str, payload: ConfirmIn) -> dict[str, Any]:
        require_project(pid)
        orch = make_orchestrator()

        def _do():
            try:
                return orch.confirm(pid, payload.answers, generate=payload.generate)
            except KeyError as exc:
                raise _error(400, "UNKNOWN_CONFIRMATION_TARGET", str(exc)) from None
            except ValueError as exc:
                if isinstance(exc, AgentError):
                    raise
                raise _error(400, "INVALID_ANSWER", str(exc)) from None

        return _run_agent(_do)

    # ---------------------------------------------------------------- params
    @app.post("/api/projects/{pid}/params")
    def edit_params(pid: str, payload: ParamsIn) -> dict[str, Any]:
        require_project(pid)
        if not payload.edits:
            raise _error(400, "EMPTY_EDITS", "edits must be a non-empty object {parameter: number}")
        clean: dict[str, float | int] = {}
        for name, val in payload.edits.items():
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise _error(400, "INVALID_EDIT", f"edit for {name!r} must be numeric, got {val!r}")
            clean[name] = val
        orch = make_orchestrator()
        return _run_agent(lambda: orch.edit_params(pid, clean))

    # ------------------------------------------------------------- artifacts
    @app.get("/api/projects/{pid}/versions/{version}/artifacts/{kind:path}")
    def get_artifact(pid: str, version: int, kind: str):
        require_project(pid)
        if version < 1:
            raise _error(400, "INVALID_VERSION", f"invalid version {version}")
        try:
            path = store.artifact_path(pid, version, kind)
        except ValueError as exc:
            raise _error(400, "INVALID_ARTIFACT_REQUEST", str(exc)) from None
        if not store.version_exists(pid, version):
            raise _error(404, "VERSION_NOT_FOUND", f"version v{version} not found in project {pid}")
        if not path.exists():
            raise _error(404, "ARTIFACT_NOT_FOUND", f"artifact {kind!r} not present in v{version}")
        headers = {"X-Content-Type-Options": "nosniff"}
        if kind in ("step", "stl"):
            return FileResponse(
                path,
                media_type=_MEDIA_TYPES.get(kind, "application/octet-stream"),
                filename=f"{pid}_v{version}_{path.name}",
                headers=headers,
            )
        return FileResponse(path, media_type=_MEDIA_TYPES.get(kind, "application/octet-stream"), headers=headers)

    # ------------------------------------------------------------- approvals
    @app.get("/api/approvals")
    def approvals() -> dict[str, Any]:
        """Read-only view of red-line requests still pending (from the append-only audit JSONL)."""
        audit_path = settings.audit_path
        latest: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        if audit_path.exists():
            for line in audit_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # pragma: no cover - skip corrupt line, never deleted
                    continue
                rid = rec.get("request_id")
                if not rid:
                    continue
                if rid not in latest:
                    order.append(rid)
                latest[rid] = rec
        pending = []
        for rid in order:
            rec = latest[rid]
            if rec.get("status") == "pending" and rec.get("event") in ("request", "blocked"):
                pending.append(
                    {
                        "request_id": rid,
                        "action": rec.get("action"),
                        "reason": rec.get("reason"),
                        "payload": rec.get("payload"),
                        "payload_sha256": rec.get("payload_sha256"),
                        "status": "pending",
                        "created_at": rec.get("ts"),
                        "decided_at": rec.get("decided_at"),
                        "decided_by": rec.get("decided_by"),
                    }
                )
        return {"pending": pending, "count": len(pending), "read_only": True}

    return app


def run_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, *, data_dir: str | None = None) -> None:
    """Start uvicorn bound to 127.0.0.1 by default (never exposes the service by default)."""
    import uvicorn

    app = create_app(data_dir=data_dir)
    uvicorn.run(app, host=host, port=int(port), log_level="info")


# Module-level app for `uvicorn ais.server:app` convenience (lazy-free, no network calls at import).
app = create_app()


__all__ = ["DEFAULT_HOST", "DEFAULT_PORT", "WEB_DIR", "app", "create_app", "run_server"]
