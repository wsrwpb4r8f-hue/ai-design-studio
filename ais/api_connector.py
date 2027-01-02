"""C7：本地连接器 ↔ 云端任务真链路 API 契约（独立 FastAPI router 工厂）。

⚠️ 性质声明
------------
* **已挂 ``ais/server.py``**（统一挂载棒起 ``MOUNTED_IN_SERVER = True``）：主应用
  ``create_app()`` 挂载 ``build_connector_router()``，未显式注入调度器时退化为进程内
  仅内存空调度器（无租户 / 无连接器 / 默认禁用，敏感动作 fail-closed）；
  ``create_connector_app()`` 仍保留供离线单测 / 127.0.0.1 回环演示使用。
* **不假装连上真实云 / 真实 CAD**：``/api/v2/connector/status`` 恒返回
  ``real_cloud_connected=false``、``real_cad_connected=false``、
  ``loopback_only=true``、``default_connector_enabled=false``；执行来源只可能是
  ``injected_task`` 或本机 ``build123d_deterministic_part``。
* **零真实密钥**：连接器 HMAC 凭据都是进程内临时随机字节；``/rotate-token`` 返回的
  ``secret_hex`` 仅用于 127.0.0.1 回环演示的带外交接，响应里明确标
  ``ephemeral_loopback_only=true``。生产部署必须改走带外安全通道 + KMS。

路由一览（前缀 ``/api/v2/connector``）
-------------------------------------
* 只读 / 运维：``GET /status``、``GET /audit/verify``、``GET /jobs/{job_id}?tenant_id=``、
  ``GET /connectors``、``GET /connectors/{connector_id}``
* 用户侧：``POST /jobs``（提交：RBAC + 配额预占 + 入队 + 幂等）、
  ``POST /jobs/{job_id}/cancel``、``POST /settlements/{settle_entry_id}/reverse``、
  ``POST /maintenance/reap-leases``、``POST /connectors/{connector_id}/rotate-token``、
  ``POST /connectors/{connector_id}/revoke-token``
* 连接器签名侧（HMAC-SHA256 头 ``X-AIS-*``，签名覆盖实际 path + 原始 body）：
  ``POST /jobs/claim``、``POST /jobs/{job_id}/heartbeat``、``POST /jobs/{job_id}/progress``、
  ``POST /jobs/{job_id}/complete``、``POST /jobs/{job_id}/fail``、
  ``POST /jobs/{job_id}/cancel-confirm``

状态码口径：签名缺失 / 篡改 / 时间戳越界 / 吊销 = 401；nonce 重放 = 409；
跨租户 = 403；任务不存在 = 404；配额超限 = 429；结构非法 = 422。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from ais.cloud.connector_runtime import (
    API_PREFIX,
    CONNECTOR_OK,
    CONNECTOR_RUNTIME_VERSION,
    CloudJobDispatcher,
    ConnectorRuntimeError,
)
from ais.cloud.models import CloudContractError, Principal, Role

MOUNTED_IN_SERVER = True
MODULE_NAME = "connector"
CONNECTOR_API_PREFIX = API_PREFIX

__all__ = [
    "CONNECTOR_API_PREFIX",
    "MOUNTED_IN_SERVER",
    "build_connector_router",
    "create_connector_app",
]


async def _read_raw_and_json(request: Request) -> tuple[bytes, dict[str, Any] | None, str]:
    raw = await request.body()
    if not raw:
        return raw, {}, ""
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        return raw, None, "请求体不是合法 UTF-8 JSON"
    if not isinstance(obj, dict):
        return raw, None, "请求体必须是 JSON 对象"
    return raw, obj, ""


def _error(status: int, code: str, message: str, **extra: Any) -> JSONResponse:
    content: dict[str, Any] = {"ok": False, "code": code, "http_status": int(status), "message": message}
    content.update(extra)
    return JSONResponse(status_code=int(status), content=content)


def _result_response(result: dict[str, Any]) -> JSONResponse:
    status = int(result.get("http_status", 200))
    return JSONResponse(status_code=status, content=result)


def _principal_from_body(body: dict[str, Any], *, require_tenant: bool = True) -> tuple[Principal | None, JSONResponse | None]:
    tenant_id = body.get("tenant_id")
    if not isinstance(tenant_id, str) or not tenant_id:
        if require_tenant:
            return None, _error(422, "INVALID_REQUEST", "缺少 tenant_id")
        tenant_id = ""
    actor_id = body.get("actor_id", "user-editor")
    role_raw = body.get("role", "editor")
    try:
        role = Role(str(role_raw))
        principal = Principal(principal_id=str(actor_id), tenant_id=str(tenant_id), role=role)
    except (ValueError, CloudContractError) as exc:
        code = getattr(exc, "code", "INVALID_PRINCIPAL")
        message = getattr(exc, "message", str(exc))
        return None, _error(422, str(code), str(message))
    return principal, None


def _dispatcher(request: Request, fallback: CloudJobDispatcher | None) -> CloudJobDispatcher:
    state_disp = getattr(request.app.state, "connector_dispatcher", None)
    if isinstance(state_disp, CloudJobDispatcher):
        return state_disp
    if fallback is not None:
        return fallback
    raise ConnectorRuntimeError("DISPATCHER_NOT_CONFIGURED", "app.state.connector_dispatcher 未设置", 503)


def build_connector_router(dispatcher: CloudJobDispatcher | None = None) -> APIRouter:
    """构造连接器路由（已挂载进 ``ais/server.py``；未注入调度器时用进程内仅内存空调度器）。"""
    # 主应用挂载时未显式注入调度器 → 每 app 一个仅内存空调度器（无租户/无连接器，默认禁用），
    # 不涉及任何网络；显式 app.state.connector_dispatcher 仍优先（测试 / 回环注入点）。
    if dispatcher is None:
        dispatcher = CloudJobDispatcher()
    router = APIRouter(prefix=CONNECTOR_API_PREFIX, tags=[MODULE_NAME])

    # ------------------------------ 只读 / 运维 ------------------------------ #
    @router.get("/status")
    async def connector_status(request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        local = getattr(request.app.state, "local_connector", None)
        local_status = None
        if local is not None and hasattr(local, "status"):
            try:
                local_status = local.status()
            except Exception:
                local_status = None
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "module": MODULE_NAME,
                "runtime_version": CONNECTOR_RUNTIME_VERSION,
                "mounted_in_server": MOUNTED_IN_SERVER,
                "loopback_only": True,
                "real_cloud_connected": False,
                "real_cad_connected": False,
                "default_connector_enabled": False,
                "local_connector": local_status,
                "dispatcher": disp.status(),
            },
        )

    @router.get("/audit/verify")
    async def connector_audit_verify(request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        audit_violations = list(disp.verify_audit_chain())
        invariant_violations = list(disp.verify())
        return JSONResponse(
            status_code=200,
            content={
                "ok": len(audit_violations) == 0 and len(invariant_violations) == 0,
                "code": CONNECTOR_OK if not audit_violations and not invariant_violations else "INVARIANTS_VIOLATED",
                "http_status": 200,
                "audit_chain_ok": len(audit_violations) == 0,
                "audit_violations": audit_violations,
                "invariant_violations": invariant_violations,
                "audit_event_count": disp.audit_sink.count(),
            },
        )

    @router.get("/connectors")
    async def connector_list(request: Request, tenant_id: str | None = None) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        items = disp.registry.list_connectors(tenant_id=tenant_id)
        return JSONResponse(status_code=200, content={"ok": True, "http_status": 200, "connectors": items})

    @router.get("/connectors/{connector_id}")
    async def connector_describe(connector_id: str, request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        try:
            info = disp.describe_connector(connector_id)
        except ConnectorRuntimeError as exc:
            return _error(exc.http_status, exc.code, exc.message)
        return JSONResponse(status_code=200, content={"ok": True, "http_status": 200, "connector": info})

    # ------------------------------ 用户侧 ------------------------------ #
    @router.post("/jobs")
    async def connector_submit_job(request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        _raw, body, err = await _read_raw_and_json(request)
        if body is None:
            return _error(422, "INVALID_REQUEST", err)
        principal, perr = _principal_from_body(body)
        if perr is not None:
            return perr
        assert principal is not None
        tenant_id = str(body["tenant_id"])
        project_id = body.get("project_id")
        dimension = body.get("dimension")
        amount = body.get("amount")
        idempotency_key = body.get("idempotency_key")
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        job_id = body.get("job_id")
        try:
            res = disp.submit_job(
                principal,
                tenant_id=tenant_id,
                project_id=str(project_id) if project_id is not None else "",
                dimension=str(dimension) if dimension is not None else "",
                amount=amount,  # type: ignore[arg-type]
                idempotency_key=str(idempotency_key) if idempotency_key is not None else "",
                params=params,
                job_id=str(job_id) if job_id is not None else None,
            )
        except CloudContractError as exc:
            return _error(422, exc.code, exc.message)
        content = {
            "ok": res.ok,
            "code": res.code,
            "http_status": res.http_status,
            "message": res.message,
            "operation": res.operation,
            "job_id": res.job_id,
            "job_status": res.job_status,
            "replayed": res.replayed,
            "reserve_entry_id": res.reserve_entry_id,
            "trace_id": res.trace_id,
            "reason_code": res.reason_code,
            "service": res.to_dict(),
        }
        return JSONResponse(status_code=res.http_status, content=content)

    @router.post("/jobs/{job_id}/cancel")
    async def connector_cancel_job(job_id: str, request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        _raw, body, err = await _read_raw_and_json(request)
        if body is None:
            return _error(422, "INVALID_REQUEST", err)
        principal, perr = _principal_from_body(body)
        if perr is not None:
            return perr
        assert principal is not None
        try:
            res = disp.cancel_job(
                principal,
                tenant_id=str(body["tenant_id"]),
                job_id=job_id,
                reason=str(body.get("reason", "") or ""),
            )
        except CloudContractError as exc:
            return _error(422, exc.code, exc.message)
        content = {
            "ok": res.ok,
            "code": res.code,
            "http_status": res.http_status,
            "message": res.message,
            "operation": res.operation,
            "job_id": res.job_id,
            "job_status": res.job_status,
            "cancel_outcome": res.cancel_outcome,
            "release_entry_id": res.release_entry_id,
            "reason_code": res.reason_code,
            "trace_id": res.trace_id,
            "service": res.to_dict(),
        }
        return JSONResponse(status_code=res.http_status, content=content)

    @router.post("/settlements/{settle_entry_id}/reverse")
    async def connector_reverse_settlement(settle_entry_id: str, request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        _raw, body, err = await _read_raw_and_json(request)
        if body is None:
            return _error(422, "INVALID_REQUEST", err)
        principal, perr = _principal_from_body(body)
        if perr is not None:
            return perr
        assert principal is not None
        try:
            res = disp.reverse_settlement(
                principal,
                tenant_id=str(body["tenant_id"]),
                settle_entry_id=settle_entry_id,
                idempotency_key=str(body.get("idempotency_key", "") or ""),
                reason=str(body.get("reason", "") or ""),
            )
        except CloudContractError as exc:
            return _error(422, exc.code, exc.message)
        content = {
            "ok": res.ok,
            "code": res.code,
            "http_status": res.http_status,
            "message": res.message,
            "operation": res.operation,
            "job_id": res.job_id,
            "reverse_entry_id": res.reverse_entry_id,
            "reason_code": res.reason_code,
            "trace_id": res.trace_id,
            "service": res.to_dict(),
        }
        return JSONResponse(status_code=res.http_status, content=content)

    @router.post("/maintenance/reap-leases")
    async def connector_reap_leases(request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        reaped = disp.reap_expired_leases()
        return JSONResponse(status_code=200, content={"ok": True, "code": "REAPED", "http_status": 200, "reaped": reaped})

    @router.post("/connectors/{connector_id}/rotate-token")
    async def connector_rotate_token(connector_id: str, request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        _raw, body, err = await _read_raw_and_json(request)
        if body is None:
            return _error(422, "INVALID_REQUEST", err)
        grace_s = body.get("grace_s", 0.0)
        try:
            cred = disp.rotate_token(connector_id, grace_s=grace_s)
        except ConnectorRuntimeError as exc:
            return _error(exc.http_status, exc.code, exc.message)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "code": CONNECTOR_OK,
                "http_status": 200,
                "credential": cred.handoff_dict(),
                "handoff_note": "ephemeral loopback only: deliver via out-of-band secure channel in production",
            },
        )

    @router.post("/connectors/{connector_id}/revoke-token")
    async def connector_revoke_token(connector_id: str, request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        _raw, body, err = await _read_raw_and_json(request)
        if body is None:
            return _error(422, "INVALID_REQUEST", err)
        try:
            if body.get("revoke_connector"):
                info = disp.revoke_connector(connector_id)
            else:
                disp.revoke_token(connector_id, key_id=body.get("key_id"))
                info = disp.describe_connector(connector_id)
        except ConnectorRuntimeError as exc:
            return _error(exc.http_status, exc.code, exc.message)
        return JSONResponse(status_code=200, content={"ok": True, "code": CONNECTOR_OK, "http_status": 200, "connector": info})

    @router.get("/jobs/{job_id}")
    async def connector_get_job(job_id: str, request: Request, tenant_id: str | None = None) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        if not tenant_id:
            return _error(422, "INVALID_REQUEST", "缺少查询参数 tenant_id")
        info = disp.get_job(tenant_id, job_id)
        if info is None:
            return _error(404, "JOB_NOT_FOUND", f"找不到任务 {job_id!r}", job_id=job_id)
        return JSONResponse(status_code=200, content={"ok": True, "http_status": 200, "job_id": job_id, **info})

    # ------------------------------ 连接器签名侧 ------------------------------ #
    @router.post("/jobs/claim")
    async def connector_claim(request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        raw, body, err = await _read_raw_and_json(request)
        if body is None:
            return _error(422, "INVALID_REQUEST", err)
        try:
            result = disp.claim_next_job(
                headers=request.headers,
                method="POST",
                path=request.url.path,
                body=raw,
                job_id=body.get("job_id"),
                requested_tenant_id=body.get("tenant_id"),
            )
        except CloudContractError as exc:
            return _error(422, exc.code, exc.message)
        return _result_response(result)

    @router.post("/jobs/{job_id}/heartbeat")
    async def connector_heartbeat(job_id: str, request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        raw, body, err = await _read_raw_and_json(request)
        if body is None:
            return _error(422, "INVALID_REQUEST", err)
        try:
            result = disp.heartbeat(
                headers=request.headers,
                method="POST",
                path=request.url.path,
                body=raw,
                job_id=job_id,
                progress=body.get("progress"),
            )
        except CloudContractError as exc:
            return _error(422, exc.code, exc.message)
        return _result_response(result)

    @router.post("/jobs/{job_id}/progress")
    async def connector_progress(job_id: str, request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        raw, body, err = await _read_raw_and_json(request)
        if body is None:
            return _error(422, "INVALID_REQUEST", err)
        try:
            result = disp.heartbeat(
                headers=request.headers,
                method="POST",
                path=request.url.path,
                body=raw,
                job_id=job_id,
                progress=body.get("progress"),
            )
        except CloudContractError as exc:
            return _error(422, exc.code, exc.message)
        return _result_response(result)

    @router.post("/jobs/{job_id}/complete")
    async def connector_complete(job_id: str, request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        raw, body, err = await _read_raw_and_json(request)
        if body is None:
            return _error(422, "INVALID_REQUEST", err)
        try:
            result = disp.complete_job(
                headers=request.headers,
                method="POST",
                path=request.url.path,
                body=raw,
                job_id=job_id,
                result=body.get("result"),
                result_sha256=body.get("result_sha256"),
                actual=body.get("actual"),
                execution_source=body.get("execution_source"),
                reason=str(body.get("reason", "") or ""),
            )
        except CloudContractError as exc:
            return _error(422, exc.code, exc.message)
        return _result_response(result)

    @router.post("/jobs/{job_id}/fail")
    async def connector_fail(job_id: str, request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        raw, body, err = await _read_raw_and_json(request)
        if body is None:
            return _error(422, "INVALID_REQUEST", err)
        try:
            result = disp.fail_job(
                headers=request.headers,
                method="POST",
                path=request.url.path,
                body=raw,
                job_id=job_id,
                error_code=body.get("error_code"),
                last_error=str(body.get("last_error", "") or ""),
            )
        except CloudContractError as exc:
            return _error(422, exc.code, exc.message)
        return _result_response(result)

    @router.post("/jobs/{job_id}/cancel-confirm")
    async def connector_cancel_confirm(job_id: str, request: Request) -> JSONResponse:
        disp = _dispatcher(request, dispatcher)
        raw, body, err = await _read_raw_and_json(request)
        if body is None:
            return _error(422, "INVALID_REQUEST", err)
        try:
            result = disp.confirm_cancel(
                headers=request.headers,
                method="POST",
                path=request.url.path,
                body=raw,
                job_id=job_id,
                reason=str(body.get("reason", "") or ""),
            )
        except CloudContractError as exc:
            return _error(422, exc.code, exc.message)
        return _result_response(result)

    return router


def create_connector_app(dispatcher: CloudJobDispatcher | None = None) -> FastAPI:
    """独立演示 app（不含 ais/server.py 任何既有路由；仅供 TestClient / 回环演示）。"""
    app = FastAPI(title="AIS Connector Loopback API", version="c7-connector-v1")
    disp = dispatcher if dispatcher is not None else CloudJobDispatcher()
    app.state.connector_dispatcher = disp
    app.include_router(build_connector_router(disp))
    return app
