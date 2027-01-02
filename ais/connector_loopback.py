"""C7：本地回环 HTTP 服务端 / 客户端（仅 127.0.0.1，纯 stdlib）。

从 ``ais/cloud/connector_runtime.py`` 拆出：让 ``ais/cloud`` 包保持 Phase 5 冻结的
「零 http / socket / urllib 导入」静态边界（既有 ``test_phase5_cloud_blueprint.py`` 守护），
真正的回环网络代码只存在于本模块，且强制只绑定 / 连接 ``127.0.0.1``。

* ``LoopbackConnectorServer``：stdlib ``http.server.ThreadingHTTPServer`` 绑定
  ``127.0.0.1:0``（随机端口），把连接器侧签名路由到 ``CloudJobDispatcher``；
* ``LoopbackHttpTransport``：stdlib ``http.client`` 客户端，强制 ``host == "127.0.0.1"``。
* 仍然**零外部服务 / 零域名 / 零付款 / 零真实密钥**；仅用于 C7 真回环测试与本地演示。
"""

from __future__ import annotations

import http.client
import http.server
import json
import re
import threading
from typing import Any
from urllib.parse import urlsplit

from ais.cloud.connector_runtime import (
    BIND_ADDRESS_NOT_ALLOWED,
    INVALID_REQUEST,
    LOOPBACK_HOST,
    PATH_CLAIM,
    TRANSPORT_ERROR,
    CloudJobDispatcher,
    ConnectorRuntimeError,
    _resp,
)


# --------------------------------------------------------------------------- #
# 5) 真回环 HTTP（仅 127.0.0.1，纯 stdlib）
# --------------------------------------------------------------------------- #
_LOOPBACK_JOB_RE = re.compile(r"^/api/v2/connector/jobs/([a-z0-9][a-z0-9_-]{0,62})/(heartbeat|progress|complete|fail|cancel-confirm)$")


def _parse_body_json(raw: bytes) -> tuple[dict[str, Any] | None, str]:
    if not raw:
        return {}, ""
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception:
        return None, "请求体不是合法 UTF-8 JSON"
    if not isinstance(obj, dict):
        return None, "请求体必须是 JSON 对象"
    return obj, ""


def _route_loopback(dispatcher: CloudJobDispatcher, path: str, headers: Any, raw: bytes) -> dict[str, Any]:
    """回环服务端最小路由：只暴露连接器侧签名端点（提交/取消/冲正走调度器直接调用或 API）。"""
    if path == PATH_CLAIM:
        body, err = _parse_body_json(raw)
        if body is None:
            return _resp(False, INVALID_REQUEST, 422, err)
        return dispatcher.claim_next_job(
            headers=headers,
            method="POST",
            path=path,
            body=raw,
            job_id=body.get("job_id"),
            requested_tenant_id=body.get("tenant_id"),
        )
    match = _LOOPBACK_JOB_RE.match(path)
    if match is None:
        return _resp(False, "NOT_FOUND", 404, "回环服务端只提供连接器侧签名路由")
    job_id, leaf = match.group(1), match.group(2)
    body, err = _parse_body_json(raw)
    if body is None:
        return _resp(False, INVALID_REQUEST, 422, err)
    if leaf in ("heartbeat", "progress"):
        return dispatcher.heartbeat(
            headers=headers, method="POST", path=path, body=raw, job_id=job_id, progress=body.get("progress")
        )
    if leaf == "complete":
        return dispatcher.complete_job(
            headers=headers,
            method="POST",
            path=path,
            body=raw,
            job_id=job_id,
            result=body.get("result"),
            result_sha256=body.get("result_sha256"),
            actual=body.get("actual"),
            execution_source=body.get("execution_source"),
            reason=str(body.get("reason", "") or ""),
        )
    if leaf == "fail":
        return dispatcher.fail_job(
            headers=headers,
            method="POST",
            path=path,
            body=raw,
            job_id=job_id,
            error_code=body.get("error_code"),
            last_error=str(body.get("last_error", "") or ""),
        )
    return dispatcher.confirm_cancel(
        headers=headers, method="POST", path=path, body=raw, job_id=job_id, reason=str(body.get("reason", "") or "")
    )


class _LoopbackHandler(http.server.BaseHTTPRequestHandler):
    server_version = "AISConnectorLoopback/1.0"
    dispatcher: CloudJobDispatcher | None = None

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 静默测试日志
        return

    def do_POST(self) -> None:  # noqa: N802 - stdlib 命名
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b""
        path = urlsplit(self.path).path
        dispatcher = self.dispatcher
        if dispatcher is None:  # pragma: no cover - 防御性
            result = _resp(False, "NOT_CONFIGURED", 503, "回环服务端未绑定调度器")
        else:
            result = _route_loopback(dispatcher, path, self.headers, raw)
        payload = json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(int(result.get("http_status", 200)))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802
        payload = json.dumps(_resp(False, "METHOD_NOT_ALLOWED", 405, "回环服务端只接受 POST"), ensure_ascii=False).encode("utf-8")
        self.send_response(405)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class LoopbackConnectorServer:
    """真 TCP 回环服务端：只绑定 127.0.0.1 的随机端口（port=0），供 C7 真回环测试/演示。"""

    def __init__(self, dispatcher: CloudJobDispatcher, *, host: str = LOOPBACK_HOST) -> None:
        if host != LOOPBACK_HOST:
            raise ConnectorRuntimeError(BIND_ADDRESS_NOT_ALLOWED, f"回环服务端只允许绑定 {LOOPBACK_HOST}，拒绝 {host!r}")
        if not isinstance(dispatcher, CloudJobDispatcher):
            raise ConnectorRuntimeError(INVALID_REQUEST, "dispatcher 必须是 CloudJobDispatcher")
        self._dispatcher = dispatcher
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> "LoopbackConnectorServer":
        if self._server is not None:
            return self
        handler_cls = type(
            "AISConnectorLoopbackHandler",
            (_LoopbackHandler,),
            {"dispatcher": self._dispatcher},
        )
        server = http.server.ThreadingHTTPServer((LOOPBACK_HOST, 0), handler_cls)
        server.daemon_threads = True
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        server, thread, self._server, self._thread = self._server, self._thread, None, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5.0)

    @property
    def port(self) -> int:
        if self._server is None:
            raise ConnectorRuntimeError(INVALID_REQUEST, "回环服务端尚未启动")
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{LOOPBACK_HOST}:{self.port}"

    def __enter__(self) -> "LoopbackConnectorServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()


class LoopbackHttpTransport:
    """纯 stdlib 回环 HTTP 客户端：构造时强制 host == 127.0.0.1，拒绝任何外部地址。"""

    def __init__(self, *, port: int, host: str = LOOPBACK_HOST, timeout: float = 10.0) -> None:
        if host != LOOPBACK_HOST:
            raise ConnectorRuntimeError(BIND_ADDRESS_NOT_ALLOWED, f"回环传输只允许连接 {LOOPBACK_HOST}，拒绝 {host!r}")
        if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
            raise ConnectorRuntimeError(INVALID_REQUEST, "port 必须是 1..65535 的整数")
        self.host = host
        self.port = port
        self.timeout = float(timeout)

    def __call__(self, method: str, path: str, headers: dict[str, str], body: bytes) -> tuple[int, dict[str, Any]]:
        if not isinstance(path, str) or not path.startswith("/") or "://" in path:
            raise ConnectorRuntimeError(INVALID_REQUEST, "回环传输只接受相对 path（不允许绝对 URL）")
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        request_headers = dict(headers)
        request_headers["Content-Type"] = "application/json; charset=utf-8"
        request_headers["Content-Length"] = str(len(body))
        try:
            conn.request(method.upper(), path, body=body, headers=request_headers)
            response = conn.getresponse()
            raw = response.read()
            status = int(response.status)
        finally:
            conn.close()
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            data = _resp(False, TRANSPORT_ERROR, status, "回环响应不是合法 JSON")
        if not isinstance(data, dict):
            data = _resp(False, TRANSPORT_ERROR, status, "回环响应不是 JSON 对象")
        return status, data


__all__ = ["LoopbackConnectorServer", "LoopbackHttpTransport"]
