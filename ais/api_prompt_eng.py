"""D2 提示词工程 HTTP API（独立 FastAPI router 工厂）。

⚠️ 挂载声明
-----------
* **已挂 ``ais/server.py``**（统一挂载棒起 ``MOUNTED_IN_SERVER = True``）：主应用
  ``create_app()`` 已 include ``build_prompt_eng_router()``；本模块仍提供独立测试/演示 app
  ``create_prompt_eng_app()`` 供 ``fastapi.testclient.TestClient`` 离线单测。
* **诚实边界**：确定性规则引擎，``llm_connected=false``、``external_calls=false``、
  ``simulation_performed=false``、``fea_performed=false``；不是 LLM 提示词补全服务，
  不做 FEA/报价，不自动修改用户参数。

路由一览（前缀 ``/api/v2/prompt-eng``）::

    GET  /status                                     引擎/能力/规则清单（诚实声明）
    POST /optimize                                   单次优化：原始 vs 优化对比保留（rev 1）
    POST /contradictions                             需求矛盾检查（传 state 或 text）
    POST /routes                                     不同设计路线推荐（传 state 或 text）
    POST /sessions                                   新建多轮对话会话（初始需求）
    GET  /sessions/{session_id}                      会话当前状态 + 轮次 + 修订链
    POST /sessions/{session_id}/messages             发送一条修改/确认/取消/回退指令
    POST /sessions/{session_id}/confirm              确认应用待确认修改
    POST /sessions/{session_id}/cancel               取消待确认修改
    POST /sessions/{session_id}/rollback             一键回退到任意历史轮次
    GET  /sessions/{session_id}/rollback-points      回退点列表

成功统一 ``{"ok": true, "module": "prompt_engineering", ...}``；失败统一
``{"ok": false, "module": "prompt_engineering", "error": {"code", "message", ...}}``。
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from ais.prompt_eng import MODULE_VERSION
from ais.prompt_eng.contradictions import RULE_IDS, detect_contradictions
from ais.prompt_eng.dialogue import DialogueSession
from ais.prompt_eng.errors import PromptEngError
from ais.prompt_eng.revision import (
    DEFAULT_TOLERANCE_BY_PROCESS,
    optimize_prompt,
    build_initial_state,
)
from ais.prompt_eng.routes import ROUTE_NAMES, recommend_routes
from ais.prompt_eng.schema import FIELD_ORDER, validate_state

MODULE_NAME = "prompt_engineering"
ROUTER_PREFIX = "/api/v2/prompt-eng"
MOUNTED_IN_SERVER = True

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

__all__ = [
    "MODULE_NAME",
    "ROUTER_PREFIX",
    "MOUNTED_IN_SERVER",
    "SessionStore",
    "build_prompt_eng_router",
    "create_prompt_eng_app",
]


class SessionStore:
    """进程内多轮对话会话仓库（线程安全、零持久化、零外呼）。"""

    def __init__(self) -> None:
        self._sessions: dict[str, DialogueSession] = {}
        self._lock = threading.Lock()

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)

    def create(self, initial_text: str, session_id: str | None = None) -> DialogueSession:
        if session_id is None:
            sid = f"pe-{uuid.uuid4().hex[:12]}"
        else:
            if not isinstance(session_id, str) or not _SESSION_ID_RE.match(session_id):
                raise PromptEngError(
                    "INVALID_SESSION_ID",
                    "session_id 只允许 1–64 位字母/数字/下划线/连字符，且以字母或数字开头",
                    session_id=session_id,
                )
            sid = session_id
        session = DialogueSession(initial_text, session_id=sid)
        with self._lock:
            if sid in self._sessions:
                raise PromptEngError("SESSION_EXISTS", f"会话已存在：{sid}", session_id=sid)
            self._sessions[sid] = session
        return session

    def get(self, session_id: str) -> DialogueSession:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise PromptEngError("SESSION_NOT_FOUND", f"会话不存在：{session_id}", session_id=session_id)
        return session


# --------------------------------------------------------------------------- #
# 响应 / 请求辅助
# --------------------------------------------------------------------------- #
def _success(payload: dict[str, Any] | None = None) -> JSONResponse:
    body: dict[str, Any] = {"ok": True, "module": MODULE_NAME, "module_version": MODULE_VERSION}
    if payload:
        body.update(payload)
    return JSONResponse(status_code=200, content=body)


def _error(status: int, code: str, message: str, **details: Any) -> JSONResponse:
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error.update(details)
    return JSONResponse(status_code=int(status), content={"ok": False, "module": MODULE_NAME, "error": error})


def _from_prompt_eng_error(exc: PromptEngError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.http_status,
        content={"ok": False, "module": MODULE_NAME, "error": exc.to_dict()},
    )


async def _read_json_object(request: Request, *, allow_empty: bool = False) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        if allow_empty:
            return {}
        raise PromptEngError("INVALID_BODY", "请求体必须是 JSON 对象（不能为空）", http_status=400)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        raise PromptEngError("INVALID_BODY", "请求体不是合法 UTF-8 JSON", http_status=400)
    if not isinstance(obj, dict):
        raise PromptEngError("INVALID_BODY", "请求体必须是 JSON 对象", http_status=400)
    return obj


def _get_store(request: Request) -> SessionStore:
    state = request.app.state
    store = getattr(state, "prompt_eng_store", None)
    if store is None:
        store = SessionStore()
        state.prompt_eng_store = store
    return store


def _resolve_state_from_body(body: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """从 {"state": {...}} 或 {"text": "..."} 解析出规范化状态；返回 (state, derived_from_text)。"""
    has_state = "state" in body
    has_text = "text" in body
    if has_state and has_text:
        raise PromptEngError("INVALID_BODY", "state 和 text 只能二选一", http_status=400)
    if has_state:
        return validate_state(body["state"]), False
    if has_text:
        text = body["text"]
        if not isinstance(text, str) or not text.strip():
            raise PromptEngError("INVALID_STATE", "text 必须是非空字符串", field="text")
        return build_initial_state(text)["state"], True
    raise PromptEngError("INVALID_BODY", "请求体需要 state（结构化状态）或 text（自然语言需求）之一", http_status=400)


# --------------------------------------------------------------------------- #
# Router 工厂
# --------------------------------------------------------------------------- #
def build_prompt_eng_router() -> APIRouter:
    api = APIRouter(prefix=ROUTER_PREFIX, tags=["prompt-engineering"])

    # ------------------------------------------------------------------ status
    @api.get("/status")
    def get_status() -> JSONResponse:
        return _success(
            {
                "status": "ok",
                "mounted_in_server": MOUNTED_IN_SERVER,
                "router_prefix": ROUTER_PREFIX,
                "engine": "deterministic_rule_based",
                "llm_connected": False,
                "external_calls": False,
                "simulation_performed": False,
                "fea_performed": False,
                "new_dependencies": 0,
                "features": [
                    "prompt_revision_and_diff",
                    "contradiction_detection",
                    "design_route_recommendation",
                    "iterative_dialogue_revision",
                ],
                "contradiction_rules": list(RULE_IDS),
                "contradiction_rule_count": len(RULE_IDS),
                "route_templates": ROUTE_NAMES,
                "default_tolerance_by_process": DEFAULT_TOLERANCE_BY_PROCESS,
                "state_fields": list(FIELD_ORDER),
                "disclaimer": (
                    "确定性规则引擎：非 LLM、非仿真、非 FEA、非商业报价；矛盾检查只给建议，不自动修改用户参数。"
                ),
            }
        )

    # ---------------------------------------------------------------- optimize
    @api.post("/optimize")
    async def post_optimize(request: Request) -> JSONResponse:
        try:
            body = await _read_json_object(request)
            original_text = body.get("original_text")
            if not isinstance(original_text, str) or not original_text.strip():
                raise PromptEngError("INVALID_ORIGINAL_TEXT", "请求体需要非空字符串 original_text")
            note = body.get("note", "")
            if not isinstance(note, str):
                raise PromptEngError("INVALID_BODY", "note 必须是字符串", http_status=400)
            rev = optimize_prompt(original_text, note=note)
            check = detect_contradictions(rev.state)
        except PromptEngError as exc:
            return _from_prompt_eng_error(exc)
        return _success(
            {
                "revision": rev.to_dict(),
                "contradictions": check["contradictions"],
                "contradiction_count": check["count"],
                "has_critical": check["has_critical"],
                "has_warn": check["has_warn"],
            }
        )

    # ------------------------------------------------------------ contradictions
    @api.post("/contradictions")
    async def post_contradictions(request: Request) -> JSONResponse:
        try:
            body = await _read_json_object(request)
            state, derived = _resolve_state_from_body(body)
            result = detect_contradictions(state)
        except PromptEngError as exc:
            return _from_prompt_eng_error(exc)
        payload: dict[str, Any] = {"result": result}
        payload.update(result)
        if derived:
            payload["derived_state"] = state
        return _success(payload)

    # -------------------------------------------------------------------- routes
    @api.post("/routes")
    async def post_routes(request: Request) -> JSONResponse:
        try:
            body = await _read_json_object(request)
            state, derived = _resolve_state_from_body(body)
            rec = recommend_routes(state)
        except PromptEngError as exc:
            return _from_prompt_eng_error(exc)
        payload: dict[str, Any] = {"recommendation": rec}
        payload.update(rec)
        if derived:
            payload["derived_state"] = state
        return _success(payload)

    # ------------------------------------------------------------------ sessions
    @api.post("/sessions")
    async def post_session(request: Request) -> JSONResponse:
        try:
            body = await _read_json_object(request)
            initial_text = body.get("initial_text")
            if not isinstance(initial_text, str) or not initial_text.strip():
                raise PromptEngError("INVALID_ORIGINAL_TEXT", "请求体需要非空字符串 initial_text")
            session_id = body.get("session_id")
            session = _get_store(request).create(initial_text, session_id=session_id)
        except PromptEngError as exc:
            return _from_prompt_eng_error(exc)
        return _success({"session": session.to_dict()})

    @api.get("/sessions/{session_id}")
    def get_session(session_id: str, request: Request) -> JSONResponse:
        try:
            session = _get_store(request).get(session_id)
        except PromptEngError as exc:
            return _from_prompt_eng_error(exc)
        return _success({"session": session.to_dict()})

    @api.post("/sessions/{session_id}/messages")
    async def post_message(session_id: str, request: Request) -> JSONResponse:
        try:
            session = _get_store(request).get(session_id)
            body = await _read_json_object(request)
            text = body.get("text")
            if not isinstance(text, str) or not text.strip():
                raise PromptEngError("INVALID_INSTRUCTION", "请求体需要非空字符串 text")
            result = session.apply_message(text)
        except PromptEngError as exc:
            return _from_prompt_eng_error(exc)
        return _success(result)

    @api.post("/sessions/{session_id}/confirm")
    async def post_confirm(session_id: str, request: Request) -> JSONResponse:
        try:
            session = _get_store(request).get(session_id)
            body = await _read_json_object(request, allow_empty=True)
            cid = body.get("confirmation_id")
            if cid is not None and not isinstance(cid, str):
                raise PromptEngError("INVALID_BODY", "confirmation_id 必须是字符串", http_status=400)
            result = session.confirm(cid)
        except PromptEngError as exc:
            return _from_prompt_eng_error(exc)
        return _success(result)

    @api.post("/sessions/{session_id}/cancel")
    async def post_cancel(session_id: str, request: Request) -> JSONResponse:
        try:
            session = _get_store(request).get(session_id)
            body = await _read_json_object(request, allow_empty=True)
            cid = body.get("confirmation_id")
            if cid is not None and not isinstance(cid, str):
                raise PromptEngError("INVALID_BODY", "confirmation_id 必须是字符串", http_status=400)
            result = session.cancel(cid)
        except PromptEngError as exc:
            return _from_prompt_eng_error(exc)
        return _success(result)

    @api.post("/sessions/{session_id}/rollback")
    async def post_rollback(session_id: str, request: Request) -> JSONResponse:
        try:
            session = _get_store(request).get(session_id)
            body = await _read_json_object(request)
            target = body.get("target_turn")
            if isinstance(target, bool) or not isinstance(target, int):
                raise PromptEngError("INVALID_TARGET", "target_turn 必须是整数（0 起的轮次号）")
            result = session.rollback(target)
        except PromptEngError as exc:
            return _from_prompt_eng_error(exc)
        return _success(result)

    @api.get("/sessions/{session_id}/rollback-points")
    def get_rollback_points(session_id: str, request: Request) -> JSONResponse:
        try:
            session = _get_store(request).get(session_id)
        except PromptEngError as exc:
            return _from_prompt_eng_error(exc)
        return _success(
            {
                "session_id": session_id,
                "current_turn": session.current_turn,
                "current_version": session.current_turn + 1,
                "rollback_points": session.rollback_points(),
            }
        )

    return api


def create_prompt_eng_app(store: SessionStore | None = None) -> FastAPI:
    """独立 FastAPI app（不挂 server.py），供 TestClient 离线测试 / 本地演示。"""
    app = FastAPI(
        title="AI Design Studio — D2 Prompt Engineering API (standalone, not mounted in server.py)",
        version=MODULE_VERSION,
    )
    app.state.prompt_eng_store = store if store is not None else SessionStore()
    app.include_router(build_prompt_eng_router())
    return app
