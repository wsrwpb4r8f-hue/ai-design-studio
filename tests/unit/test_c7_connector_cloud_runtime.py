"""C7：本地连接器 ↔ 云端任务队列/Worker 真链路单测（纯本地、仅 127.0.0.1 回环、零外呼）。

覆盖范围
--------
* **正常闭环**：提交（RBAC + 配额预占 + 入队 + 幂等）→ 连接器签名轮询领单 → 心跳 / 进度 →
  执行（注入任务 ``injected_task`` 或真实 ``build123d`` 确定性小件
  ``build123d_deterministic_part``）→ 结果 SHA-256 回传 → 云端独立重算验签 → 配额结算
  （多退少补）→ 审计哈希链完整（``verify() == ()``）。
* **真回环 HTTP**：FastAPI ``TestClient`` 路由工厂 ``ais/api_connector.py`` 全路由实测；
  纯 stdlib ``LoopbackConnectorServer``（127.0.0.1 随机端口）+ ``LoopbackHttpTransport``
  真 TCP 回环端到端。
* **安全拦截**：篡改签名 401、重放 nonce 409、过期时间戳 401、跨租户领单 403、
  吊销令牌 401、令牌轮换宽限期与过期 401、缺签名头 401、未知连接器 / 未知 key 401。
* **故障与队列**：心跳续租、租约超时回收重新入队、重试耗尽 / 不可重试进 DLQ 自动释放、
  指数退避、可重试重领、完成幂等重放 / 冲突、结果摘要不一致 422、超额结算拒绝、
  取消传播（queued 立即释放 / running 收到中止信号 → confirm-cancel → 释放）、
  冲正（owner 允许 / editor 权限拒绝 / 防二次冲正）。
* **诚实与边界**：连接器默认禁用（``enabled=false``、``real_cloud_connected=false``、
  ``real_cad_connected=false``）、禁用时零传输调用、零新依赖（AST）、零外呼、
  11 个受保护文件相对原基线 ``6412999`` 严格 0 字节改动；``ais/server.py`` 单列为「只增不删、最多 +9 行」
  （C5 挂载 3 行 + C6 挂载 3 行 + C7 挂载 3 行；统一挂载棒起 ``MOUNTED_IN_SERVER = True``）；新文件无本机路径/密钥。
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import re
import socket
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ais.api_connector import CONNECTOR_API_PREFIX, MOUNTED_IN_SERVER, build_connector_router, create_connector_app
from ais.connector_executors import Build123dBoxExecutor
from ais.connector_loopback import LoopbackConnectorServer, LoopbackHttpTransport
from ais.cloud.connector_runtime import (
    API_PREFIX,
    AUTH_HEADERS_MISSING,
    BIND_ADDRESS_NOT_ALLOWED,
    CONNECTOR_DISABLED,
    CONNECTOR_ERROR_HTTP,
    CONNECTOR_NO_CREDENTIAL,
    CONNECTOR_NO_TRANSPORT,
    CONNECTOR_RUNTIME_VERSION,
    CROSS_TENANT_DENIED,
    DEFAULT_CAPABILITIES,
    HDR_CONNECTOR_ID,
    HDR_KEY_ID,
    HDR_NONCE,
    HDR_SIGNATURE,
    HDR_TENANT_ID,
    HDR_TIMESTAMP,
    JOB_CANCELED,
    JOB_CLAIMED,
    JOB_COMPLETED,
    NO_JOB_AVAILABLE,
    NONCE_REPLAYED,
    PATH_CLAIM,
    PATH_JOB_CANCEL_CONFIRM,
    PATH_JOB_COMPLETE,
    PATH_JOB_FAIL,
    PATH_JOB_HEARTBEAT,
    PATH_JOB_PROGRESS,
    RESULT_HASH_MISMATCH,
    SIGNATURE_INVALID,
    TIMESTAMP_OUT_OF_WINDOW,
    TOKEN_EXPIRED,
    TOKEN_REVOKED,
    UNKNOWN_CONNECTOR,
    UNKNOWN_KEY,
    CloudJobDispatcher,
    ConnectorCredential,
    ConnectorExecutionError,
    ConnectorRegistry,
    ConnectorRuntimeError,
    InjectedTaskExecutor,
    LocalConnectorRuntime,
    NonceStore,
    build_signed_headers,
    canonical_request_bytes,
    compute_signature,
    deterministic_echo_task,
    path_for,
    sign_connector_request,
    verify_signed_request,
)
from ais.cloud.models import CloudContractError, Principal, Role
from ais.cloud.queue_contract import QueuePolicy

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMMIT = "641299984d95f7069629afed72a4672429eb8a61"
SECRET = b"c7-test-secret-0123456789abcdef"
SECRET_B = b"c7-other-secret-0123456789abcdef"
PROTECTED_FILES = [
    "ais/llm/prompts.py",
    "ais/checks/assertions.py",
    "docs/schema/prompt_lock.m3_v2.json",
    "docs/schema/prompt_lock.m3_v3.json",
    "docs/schema/prompt_lock.m3_v4.json",
    ".github/workflows/ci.yml",
    "docs/schema/cloud_contract.v1.schema.json",
    "docs/schema/cloud_contract.v1_1.schema.json",
    "docs/schema/cloud_contract.v1_2.schema.json",
    "pyproject.toml",
    "ais/assembly/drawing_svg.py",
]


# =========================================================================== #
# 辅助：假时钟 / 调度器 / 连接器 / HTTP 传输
# =========================================================================== #
class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> float:
        self.t += float(seconds)
        return self.t


def make_policy(
    *,
    max_attempts: int = 3,
    lease_ttl_s: float = 60.0,
    base_delay_s: float = 2.0,
    backoff_factor: float = 2.0,
    jitter_ratio: float = 0.0,
    idempotency_ttl_s: float = 3600.0,
) -> QueuePolicy:
    return QueuePolicy(
        max_attempts=max_attempts,
        base_delay_s=base_delay_s,
        backoff_factor=backoff_factor,
        max_delay_s=600.0,
        jitter_ratio=jitter_ratio,
        lease_ttl_s=lease_ttl_s,
        idempotency_ttl_s=idempotency_ttl_s,
    )


def make_dispatcher(
    clock: FakeClock,
    *,
    policy: QueuePolicy | None = None,
    tenant: str = "tenant-a",
    skew_seconds: float | None = None,
    **policy_kwargs: Any,
) -> CloudJobDispatcher:
    disp = CloudJobDispatcher(
        clock=clock,
        rng_sample=0.5,
        skew_seconds=skew_seconds if skew_seconds is not None else 300.0,
    )
    disp.register_tenant(tenant, plan="free", policy=policy if policy is not None else make_policy(**policy_kwargs))
    return disp


def make_client(disp: CloudJobDispatcher) -> TestClient:
    return TestClient(create_connector_app(disp))


def client_transport(client: TestClient):
    def transport(method: str, path: str, headers: dict[str, str], body: bytes) -> tuple[int, dict[str, Any]]:
        response = client.request(method, path, headers=headers, content=body)
        return response.status_code, response.json()

    return transport


def register_connector(
    disp: CloudJobDispatcher,
    *,
    tenant: str = "tenant-a",
    connector_id: str = "conn-local",
    secret: bytes = SECRET,
    capabilities: tuple[str, ...] | None = None,
) -> ConnectorCredential:
    return disp.register_connector(tenant, connector_id, secret=secret, capabilities=capabilities)


def editor(tenant: str = "tenant-a", principal_id: str = "user-editor") -> Principal:
    return Principal(principal_id=principal_id, tenant_id=tenant, role=Role.EDITOR)


def owner(tenant: str = "tenant-a", principal_id: str = "user-owner") -> Principal:
    return Principal(principal_id=principal_id, tenant_id=tenant, role=Role.OWNER)


def viewer(tenant: str = "tenant-a", principal_id: str = "user-viewer") -> Principal:
    return Principal(principal_id=principal_id, tenant_id=tenant, role=Role.VIEWER)


def submit(
    disp: CloudJobDispatcher,
    *,
    tenant: str = "tenant-a",
    project: str = "proj-one",
    dimension: str = "exports",
    amount: float = 1.0,
    key: str = "idem-1",
    params: dict[str, Any] | None = None,
    job_id: str | None = None,
    principal: Principal | None = None,
):
    return disp.submit_job(
        principal or editor(tenant),
        tenant_id=tenant,
        project_id=project,
        dimension=dimension,
        amount=amount,
        idempotency_key=key,
        params=params if params is not None else {"task": {"value": 42}},
        job_id=job_id,
    )


def make_connector(
    disp: CloudJobDispatcher,
    client: TestClient,
    clock: FakeClock,
    *,
    connector_id: str = "conn-local",
    tenant: str = "tenant-a",
    credential: ConnectorCredential | None = None,
    executor: Any = None,
    capabilities: tuple[str, ...] | None = None,
    enabled: bool = True,
    transport: Any = None,
) -> LocalConnectorRuntime:
    cred = credential
    if cred is None:
        try:
            disp.registry.describe(connector_id)
        except ConnectorRuntimeError:
            cred = register_connector(disp, tenant=tenant, connector_id=connector_id, capabilities=capabilities)
        else:
            cred = disp.registry.get_credential(connector_id)
            assert cred is not None
    return LocalConnectorRuntime(
        connector_id=connector_id,
        tenant_id=tenant,
        credential=cred,
        transport=transport if transport is not None else client_transport(client),
        executor=executor if executor is not None else InjectedTaskExecutor(deterministic_echo_task),
        capabilities=capabilities,
        clock=clock,
        enabled=enabled,
    )


def signed_call(
    client: TestClient,
    cred: ConnectorCredential,
    clock: FakeClock,
    method: str,
    path: str,
    payload: dict[str, Any] | None,
    *,
    nonce: str | None = None,
    timestamp: int | None = None,
) -> tuple[int, dict[str, Any], bytes, dict[str, str]]:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8") if payload is not None else b""
    headers = build_signed_headers(
        cred,
        method=method.upper(),
        path=path,
        body=body,
        timestamp=int(clock()) if timestamp is None else int(timestamp),
        nonce=nonce or f"nonce-{abs(hash((path, clock(), len(body)))) % 10**9:09d}",
    )
    response = client.request(method.upper(), path, headers=headers, content=body)
    return response.status_code, response.json(), body, headers


def used(disp: CloudJobDispatcher, tenant: str = "tenant-a", dimension: str = "exports") -> float:
    return disp.contract.ledger(tenant).used(dimension)


# =========================================================================== #
# 1) 诚实默认状态 / 连接器禁用
# =========================================================================== #
def test_connector_runtime_defaults_disabled_and_honest():
    clock = FakeClock()
    calls: list[tuple[str, str]] = []

    def transport(method: str, path: str, headers: dict[str, str], body: bytes):
        calls.append((method, path))
        raise AssertionError("disabled connector must not call transport")

    cred = ConnectorCredential(connector_id="conn-local", tenant_id="tenant-a", key_id="key-1", secret=SECRET)
    conn = LocalConnectorRuntime(
        connector_id="conn-local",
        tenant_id="tenant-a",
        credential=cred,
        transport=transport,
        executor=InjectedTaskExecutor(deterministic_echo_task),
        clock=clock,
    )
    status = conn.status()
    assert status["enabled"] is False
    assert status["real_cloud_connected"] is False
    assert status["real_cad_connected"] is False
    assert status["loopback_only"] is True
    assert conn.real_cloud_connected is False and conn.real_cad_connected is False
    result = conn.run_once()
    assert result.outcome == "disabled" and result.code == CONNECTOR_DISABLED and result.http_status == 403
    assert calls == [] and conn.requests_sent == 0
    assert conn.heartbeat("job-1")[0] == 403
    assert calls == []


def test_connector_missing_credential_or_transport_fails_closed():
    clock = FakeClock()
    conn = LocalConnectorRuntime(connector_id="conn-local", tenant_id="tenant-a", clock=clock, enabled=True)
    result = conn.run_once()
    assert result.outcome == "error" and result.code == CONNECTOR_NO_CREDENTIAL and result.http_status == 401
    cred = ConnectorCredential(connector_id="conn-local", tenant_id="tenant-a", key_id="key-1", secret=SECRET)
    conn.update_credential(cred)
    result2 = conn.run_once()
    assert result2.outcome == "error" and result2.code == CONNECTOR_NO_TRANSPORT and result2.http_status == 503
    assert conn.status()["real_cloud_connected"] is False


def test_dispatcher_and_api_status_are_honest():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    register_connector(disp)
    client = make_client(disp)
    d_status = disp.status()
    assert d_status["real_cloud_connected"] is False
    assert d_status["real_cad_connected"] is False
    assert d_status["loopback_only"] is True
    assert d_status["default_connector_enabled"] is False
    assert d_status["runtime_version"] == CONNECTOR_RUNTIME_VERSION
    r = client.get(CONNECTOR_API_PREFIX + "/status")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["mounted_in_server"] is True
    assert body["real_cloud_connected"] is False and body["real_cad_connected"] is False
    assert body["default_connector_enabled"] is False
    assert body["loopback_only"] is True
    assert MOUNTED_IN_SERVER is True
    assert CONNECTOR_API_PREFIX == API_PREFIX


# =========================================================================== #
# 2) 正常闭环（TestClient 回环路由）
# =========================================================================== #
def test_full_flow_submit_claim_heartbeat_complete_settle_audit():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = register_connector(disp)
    client = make_client(disp)
    params = {"task": {"alpha": 1, "beta": [2, 3]}}
    res = submit(disp, amount=1.0, key="idem-flow", params=params)
    assert res.ok and res.job_id and res.reserve_entry_id
    assert used(disp) == 1.0
    assert res.queue_code == "SUBMITTED"

    conn = make_connector(disp, client, clock, credential=cred)
    run = conn.run_once(actual=0.5)
    assert run.outcome == "completed" and run.code == JOB_COMPLETED and run.http_status == 200
    assert run.job_id == res.job_id
    assert run.execution_source == "injected_task"
    assert run.settle_entry_id
    assert run.result_sha256 and re.fullmatch(r"[0-9a-f]{64}", run.result_sha256)
    assert list(run.steps) == ["claim_requested", "claimed", "started", "validate", "digest", "executed", "complete_reported"]

    # 账本：预占 1.0 → 实际结算 0.5（多退少补）
    assert used(disp) == pytest.approx(0.5)
    entries = disp.contract.ledger("tenant-a").entries()
    kinds = [e.kind for e in entries]
    assert kinds == ["reserve", "settle"]
    assert entries[1].related_entry_id == entries[0].entry_id
    assert entries[1].amount == pytest.approx(0.5)

    # 任务状态 + 进度 + 心跳 + 完成元数据
    info = disp.get_job("tenant-a", res.job_id)
    assert info is not None
    assert info["job"]["status"] == "succeeded"
    assert info["job"]["attempts"] == 1
    assert info["heartbeat_count"] >= 3
    assert info["progress"]["progress"] == 75.0
    completion = info["completion"]
    assert completion["execution_source"] == "injected_task"
    assert completion["sha256"] == run.result_sha256
    assert completion["settle_entry_id"] == run.settle_entry_id
    assert completion["actual"] == pytest.approx(0.5)

    # 结果摘要 = 独立复算 deterministic_echo_task 的规范化 JSON
    expected = {
        "task": "echo",
        "echo": {"alpha": 1, "beta": [2, 3]},
        "input_sha256": hashlib.sha256(
            json.dumps({"alpha": 1, "beta": [2, 3]}, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest(),
        "computed_by": "deterministic_echo_task",
        "worker": res.job_id,
    }
    expected_sha = hashlib.sha256(
        json.dumps(expected, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    assert run.result_sha256 == expected_sha

    # 审计哈希链 + 全链路不变量
    assert disp.contract.ledger("tenant-a").verify_invariants() == ()
    assert disp.audit_sink.verify_invariants() == ()
    assert disp.verify_audit_chain() == ()
    assert disp.verify() == ()
    actions = [e["action"] for e in disp.audit_events()]
    assert "connector:claim" in actions and "connector:heartbeat" in actions and "connector:complete" in actions
    # 审计里绝不出现密钥明文
    dumped = json.dumps(disp.audit_events(), ensure_ascii=False)
    assert SECRET.decode() not in dumped and SECRET.hex() not in dumped

    # 再领单 → 空闲
    idle = conn.run_once()
    assert idle.outcome == "idle" and idle.code == NO_JOB_AVAILABLE


def test_build123d_real_small_part_via_loopback_api():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = register_connector(disp)
    client = make_client(disp)
    res = submit(disp, amount=1.0, key="idem-box", params={"task": {"length_mm": 20.0, "width_mm": 10.0, "height_mm": 5.0}})
    assert res.ok
    conn = make_connector(
        disp, client, clock, credential=cred, executor=Build123dBoxExecutor(), capabilities=("build123d_box",)
    )
    run = conn.run_once(actual=0.8)
    assert run.outcome == "completed" and run.code == JOB_COMPLETED
    assert run.execution_source == "build123d_deterministic_part"
    info = disp.get_job("tenant-a", res.job_id)
    assert info is not None
    result = disp._completions[res.job_id]["result"]  # noqa: SLF001 - 测试核对真实执行输出
    assert result["task"] == "build123d_box"
    assert result["is_valid"] is True
    assert result["solid_count"] == 1
    assert result["volume_mm3"] == pytest.approx(1000.0, rel=1e-9)
    assert result["bbox_mm"] == pytest.approx([20.0, 10.0, 5.0], abs=1e-6)
    assert result["step_bytes"] > 1000
    assert re.fullmatch(r"[0-9a-f]{64}", result["step_sha256"])
    recomputed = hashlib.sha256(
        json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    assert run.result_sha256 == recomputed
    assert used(disp) == pytest.approx(0.8)
    assert disp.verify() == ()
    assert conn.status()["real_cad_connected"] is False
    assert conn.status()["real_cloud_connected"] is False


def test_build123d_executor_rejects_invalid_dimensions():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    register_connector(disp)
    client = make_client(disp)
    res = submit(disp, amount=1.0, key="idem-bad-box", params={"task": {"length_mm": -5.0, "width_mm": 10.0, "height_mm": 5.0}})
    assert res.ok
    conn = make_connector(disp, client, clock, executor=Build123dBoxExecutor(), capabilities=("build123d_box",))
    run = conn.run_once()
    # INVALID_REQUEST 属于默认不可重试错误 → 直接进 DLQ 并释放预占
    assert run.outcome == "failed" and run.code == "DEAD_LETTERED"
    assert run.dlq_id and run.release_entry_id
    assert used(disp) == 0.0
    assert disp.verify() == ()


def test_true_tcp_loopback_random_port_full_flow_and_connect_targets(monkeypatch):
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = register_connector(disp)
    res = submit(disp, amount=1.0, key="idem-tcp", params={"task": {"answer": "loopback"}})
    assert res.ok

    connect_targets: list[tuple[Any, ...]] = []
    real_connect = socket.socket.connect

    def recording_connect(self, address):  # type: ignore[no-untyped-def]
        connect_targets.append(address)
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", recording_connect)

    with LoopbackConnectorServer(disp) as server:
        port = server.port
        assert port > 0
        assert server.base_url == f"http://127.0.0.1:{port}"
        transport = LoopbackHttpTransport(port=port)
        conn = LocalConnectorRuntime(
            connector_id="conn-local",
            tenant_id="tenant-a",
            credential=cred,
            transport=transport,
            executor=InjectedTaskExecutor(deterministic_echo_task),
            clock=clock,
            enabled=True,
        )
        run = conn.run_once(actual=0.25)
        assert run.outcome == "completed" and run.code == JOB_COMPLETED
        assert run.execution_source == "injected_task"
        assert used(disp) == pytest.approx(0.25)
        assert disp.verify() == ()
        assert conn.requests_sent >= 5  # claim + started/validate/digest + complete
    assert connect_targets, "expected real TCP connect calls over 127.0.0.1 loopback"
    assert all(isinstance(addr, tuple) and addr[0] == "127.0.0.1" for addr in connect_targets)
    assert all(addr[1] == port for addr in connect_targets)


def test_loopback_transport_and_server_refuse_non_loopback_hosts():
    with pytest.raises(ConnectorRuntimeError) as exc1:
        LoopbackHttpTransport(host="example.com", port=8080)
    assert exc1.value.code == BIND_ADDRESS_NOT_ALLOWED and exc1.value.http_status == 403
    with pytest.raises(ConnectorRuntimeError) as exc2:
        LoopbackHttpTransport(host="0.0.0.0", port=8080)
    assert exc2.value.code == BIND_ADDRESS_NOT_ALLOWED
    clock = FakeClock()
    disp = make_dispatcher(clock)
    with pytest.raises(ConnectorRuntimeError) as exc3:
        LoopbackConnectorServer(disp, host="0.0.0.0")
    assert exc3.value.code == BIND_ADDRESS_NOT_ALLOWED
    with pytest.raises(ConnectorRuntimeError):
        LoopbackHttpTransport(port=0)
    transport = LoopbackHttpTransport(port=1)
    with pytest.raises(ConnectorRuntimeError):
        transport("POST", "http://example.com/api", {}, b"{}")


# =========================================================================== #
# 3) 安全：HMAC 验签 / 防重放 / 时间戳 / 跨租户 / 吊销 / 轮换
# =========================================================================== #
def test_canonical_request_string_layout_and_signature_vector():
    canonical = canonical_request_bytes(
        method="POST",
        path="/api/v2/connector/jobs/claim",
        connector_id="conn-local",
        tenant_id="tenant-a",
        key_id="key-1",
        timestamp=1700000000,
        nonce="nonce-abcdef01",
        body=b'{"job_id":"j1"}',
    )
    body_hash = hashlib.sha256(b'{"job_id":"j1"}').hexdigest()
    assert canonical.decode() == "\n".join(
        ["POST", "/api/v2/connector/jobs/claim", "conn-local", "tenant-a", "key-1", "1700000000", "nonce-abcdef01", body_hash]
    )
    sig = compute_signature(SECRET, canonical)
    assert sig == __import__("hmac").new(SECRET, canonical, "sha256").hexdigest()
    assert re.fullmatch(r"[0-9a-f]{64}", sig)
    # 换行 / 控制字符注入被拒
    with pytest.raises(ConnectorRuntimeError):
        canonical_request_bytes(
            method="POST", path="/x\nGET /y", connector_id="c", tenant_id="t", key_id="key-1", timestamp=1, nonce="nonce-abcdef01", body=b""
        )
    with pytest.raises(ConnectorRuntimeError):
        canonical_request_bytes(
            method="post", path="/x", connector_id="c", tenant_id="t", key_id="key-1", timestamp=1, nonce="nonce-abcdef01", body=b""
        )


def test_tampered_signature_and_tampered_body_return_401_zero_side_effects():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = register_connector(disp)
    client = make_client(disp)
    submit(disp, amount=1.0, key="idem-sec")
    body = b"{}"
    headers = build_signed_headers(cred, method="POST", path=PATH_CLAIM, body=body, timestamp=int(clock()), nonce="nonce-tamper-01")

    # 1) 篡改签名
    bad_headers = dict(headers)
    bad_headers[HDR_SIGNATURE] = ("0" if headers[HDR_SIGNATURE][0] != "0" else "1") + headers[HDR_SIGNATURE][1:]
    r1 = client.post(PATH_CLAIM, headers=bad_headers, content=body)
    assert r1.status_code == 401 and r1.json()["code"] == SIGNATURE_INVALID

    # 2) 篡改 body（签名不变）
    r2 = client.post(PATH_CLAIM, headers=headers, content=b'{"job_id":"other"}')
    assert r2.status_code == 401 and r2.json()["code"] == SIGNATURE_INVALID

    # 3) 篡改租户头（签名不变）
    tenant_headers = dict(headers)
    tenant_headers[HDR_TENANT_ID] = "tenant-b"
    r3 = client.post(PATH_CLAIM, headers=tenant_headers, content=body)
    assert r3.status_code in (401, 403)

    # 零副作用：任务仍 queued，未被租走；审计记录 deny
    jobs = disp.contract.queue("tenant-a").jobs("tenant-a")
    assert len(jobs) == 1 and jobs[0].status == "queued"
    deny_events = disp.audit_events(action="connector:claim", decision="deny")
    assert len(deny_events) >= 2
    assert all(e["reason_code"] == SIGNATURE_INVALID for e in deny_events[:2])
    assert disp.verify() == ()


def test_missing_auth_headers_and_bad_formats_401():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    register_connector(disp)
    client = make_client(disp)
    r = client.post(PATH_CLAIM, content=b"{}")
    assert r.status_code == 401 and r.json()["code"] == AUTH_HEADERS_MISSING

    cred = register_connector(disp, connector_id="conn-2", secret=SECRET_B)
    # 非法 timestamp 格式
    headers = build_signed_headers(cred, method="POST", path=PATH_CLAIM, body=b"{}", timestamp=int(clock()), nonce="nonce-000001")
    h = dict(headers)
    h[HDR_TIMESTAMP] = "not-a-number"
    r2 = client.post(PATH_CLAIM, headers=h, content=b"{}")
    assert r2.status_code == 401 and r2.json()["code"] == "INVALID_TIMESTAMP"

    # 非法 nonce 格式（签名时也会拒绝，故手工构造头）
    h3 = dict(headers)
    h3[HDR_NONCE] = "short"
    r3 = client.post(PATH_CLAIM, headers=h3, content=b"{}")
    assert r3.status_code == 401 and r3.json()["code"] == "INVALID_NONCE"

    # 未知连接器 / 未知 key
    h4 = dict(headers)
    h4[HDR_CONNECTOR_ID] = "ghost-connector"
    r4 = client.post(PATH_CLAIM, headers=h4, content=b"{}")
    assert r4.status_code == 401 and r4.json()["code"] == UNKNOWN_CONNECTOR
    h5 = dict(headers)
    h5[HDR_KEY_ID] = "key-9"
    r5 = client.post(PATH_CLAIM, headers=h5, content=b"{}")
    assert r5.status_code == 401 and r5.json()["code"] == UNKNOWN_KEY
    assert disp.verify() == ()


def test_nonce_replay_returns_409_and_only_consumed_after_valid_signature():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = register_connector(disp)
    client = make_client(disp)
    body = b"{}"
    headers = build_signed_headers(cred, method="POST", path=PATH_CLAIM, body=body, timestamp=int(clock()), nonce="nonce-replay-01")
    r1 = client.post(PATH_CLAIM, headers=headers, content=body)
    assert r1.status_code == 200 and r1.json()["code"] == NO_JOB_AVAILABLE
    r2 = client.post(PATH_CLAIM, headers=headers, content=body)
    assert r2.status_code == 409 and r2.json()["code"] == NONCE_REPLAYED
    assert len(disp.nonces) == 1

    # 未认证请求（签名错）不得污染 nonce 表：同一 nonce 之后正确签名仍可用
    headers_bad = dict(headers)
    headers_bad[HDR_NONCE] = "nonce-poison-01"
    headers_bad[HDR_SIGNATURE] = "f" * 64
    r3 = client.post(PATH_CLAIM, headers=headers_bad, content=body)
    assert r3.status_code == 401
    good_headers = build_signed_headers(
        cred, method="POST", path=PATH_CLAIM, body=body, timestamp=int(clock()), nonce="nonce-poison-01"
    )
    r4 = client.post(PATH_CLAIM, headers=good_headers, content=body)
    assert r4.status_code == 200

    # nonce 作用域按连接器隔离：另一连接器可用同名 nonce
    cred2 = register_connector(disp, connector_id="conn-2", secret=SECRET_B)
    h6 = build_signed_headers(cred2, method="POST", path=PATH_CLAIM, body=body, timestamp=int(clock()), nonce="nonce-replay-01")
    r6 = client.post(PATH_CLAIM, headers=h6, content=body)
    assert r6.status_code == 200

    # nonce TTL 到期后可再次使用（同一连接器）
    clock.advance(601.0)
    h7 = build_signed_headers(cred, method="POST", path=PATH_CLAIM, body=body, timestamp=int(clock()), nonce="nonce-replay-01")
    r7 = client.post(PATH_CLAIM, headers=h7, content=body)
    assert r7.status_code == 200
    assert disp.verify() == ()


def test_timestamp_out_of_window_boundary_and_future_drift():
    clock = FakeClock()
    disp = make_dispatcher(clock, skew_seconds=300.0)
    cred = register_connector(disp)
    client = make_client(disp)
    body = b"{}"

    # 边界：正好 300 s 漂移仍接受
    h_ok = build_signed_headers(
        cred, method="POST", path=PATH_CLAIM, body=body, timestamp=int(clock()) - 300, nonce="nonce-skew-0001"
    )
    r_ok = client.post(PATH_CLAIM, headers=h_ok, content=body)
    assert r_ok.status_code == 200

    # 301 s 过去 → 401 TIMESTAMP_OUT_OF_WINDOW
    h_old = build_signed_headers(
        cred, method="POST", path=PATH_CLAIM, body=body, timestamp=int(clock()) - 301, nonce="nonce-skew-0002"
    )
    r_old = client.post(PATH_CLAIM, headers=h_old, content=body)
    assert r_old.status_code == 401 and r_old.json()["code"] == TIMESTAMP_OUT_OF_WINDOW

    # 未来 +301 s 同样拒绝
    h_future = build_signed_headers(
        cred, method="POST", path=PATH_CLAIM, body=body, timestamp=int(clock()) + 301, nonce="nonce-skew-0003"
    )
    r_future = client.post(PATH_CLAIM, headers=h_future, content=body)
    assert r_future.status_code == 401 and r_future.json()["code"] == TIMESTAMP_OUT_OF_WINDOW
    assert disp.verify() == ()


def test_cross_tenant_claim_returns_403_all_variants():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    disp.register_tenant("tenant-b", plan="free", policy=make_policy())
    cred_a = register_connector(disp, tenant="tenant-a", connector_id="conn-a")
    cred_b = register_connector(disp, tenant="tenant-b", connector_id="conn-b", secret=SECRET_B)
    client = make_client(disp)
    res_b = submit(disp, tenant="tenant-b", key="idem-b1", amount=1.0)
    assert res_b.ok and res_b.job_id

    # 1) 请求头租户与凭据绑定不一致（签名用 tenant-b 计算但凭据属于 tenant-a）
    headers = build_signed_headers(
        cred_a, method="POST", path=PATH_CLAIM, body=b"{}", timestamp=int(clock()), nonce="nonce-cross-01"
    )
    h = dict(headers)
    h[HDR_TENANT_ID] = "tenant-b"
    r1 = client.post(PATH_CLAIM, headers=h, content=b"{}")
    assert r1.status_code == 403 and r1.json()["code"] == CROSS_TENANT_DENIED

    # 2) 合法 tenant-a 签名，但 body 里请求 tenant-b 的任务池
    status, body, _, _ = signed_call(client, cred_a, clock, "POST", PATH_CLAIM, {"tenant_id": "tenant-b"}, nonce="nonce-cross-02")
    assert status == 403 and body["code"] == CROSS_TENANT_DENIED

    # 3) 合法 tenant-a 签名，但指定领取 tenant-b 的 job_id
    status2, body2, _, _ = signed_call(client, cred_a, clock, "POST", PATH_CLAIM, {"job_id": res_b.job_id}, nonce="nonce-cross-03")
    assert status2 == 403 and body2["code"] == CROSS_TENANT_DENIED

    # tenant-b 任务纹丝不动，仍 queued 且零预占变化
    job_b = disp.contract.queue("tenant-b").get_job(res_b.job_id)
    assert job_b is not None and job_b.status == "queued" and job_b.attempts == 0
    # tenant-b 自己的连接器可以正常领单
    status3, body3, _, _ = signed_call(client, cred_b, clock, "POST", PATH_CLAIM, {}, nonce="nonce-cross-04")
    assert status3 == 200 and body3["code"] == JOB_CLAIMED and body3["job"]["job_id"] == res_b.job_id
    assert disp.verify() == ()


def test_tenant_isolation_for_heartbeat_complete_and_job_listing():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    disp.register_tenant("tenant-b", plan="free", policy=make_policy())
    cred_a = register_connector(disp, tenant="tenant-a", connector_id="conn-a")
    cred_b = register_connector(disp, tenant="tenant-b", connector_id="conn-b", secret=SECRET_B)
    client = make_client(disp)
    res_a = submit(disp, tenant="tenant-a", key="idem-iso-a", amount=1.0)
    assert res_a.ok and res_a.job_id
    # conn-a 领单
    st, body, _, _ = signed_call(client, cred_a, clock, "POST", PATH_CLAIM, {}, nonce="nonce-iso-01")
    assert st == 200 and body["code"] == JOB_CLAIMED

    # tenant-b 连接器对 tenant-a 的任务做心跳 / 完成 / 失败 / 取消确认 → 403
    for leaf, payload in (
        ("heartbeat", {"progress": 10.0}),
        ("complete", {"result": {}, "result_sha256": "0" * 64, "actual": 1.0, "execution_source": "injected_task"}),
        ("fail", {"error_code": "EXECUTION_FAILED", "last_error": "x"}),
        ("cancel-confirm", {"reason": "x"}),
    ):
        path = f"{CONNECTOR_API_PREFIX}/jobs/{res_a.job_id}/{leaf}"
        status, rbody, _, _ = signed_call(client, cred_b, clock, "POST", path, payload, nonce=f"nonce-iso-{leaf[:4]}")
        assert status == 403, (leaf, status, rbody)
        assert rbody["code"] == CROSS_TENANT_DENIED

    # tenant-b 连接器领不到 tenant-a 的任务；tenant-b 任务列表不含 tenant-a
    st2, b2, _, _ = signed_call(client, cred_b, clock, "POST", PATH_CLAIM, {}, nonce="nonce-iso-02")
    assert st2 == 200 and b2["code"] == NO_JOB_AVAILABLE
    assert all(j.tenant_id == "tenant-b" for j in disp.contract.queue("tenant-b").jobs("tenant-b"))
    # tenant-a 任务仍归 conn-a 且 running，可正常完成
    job_a = disp.contract.queue("tenant-a").get_job(res_a.job_id)
    assert job_a is not None and job_a.status == "running" and job_a.lease_owner == "conn-a"
    assert disp.verify() == ()


def test_revoked_token_and_revoked_connector_return_401():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = register_connector(disp)
    client = make_client(disp)

    disp.revoke_token("conn-local")
    status, body, _, _ = signed_call(client, cred, clock, "POST", PATH_CLAIM, {}, nonce="nonce-rev-0001")
    assert status == 401 and body["code"] == TOKEN_REVOKED

    # 轮换出新 key 仍可用；整连接器吊销后一律 401 CONNECTOR_REVOKED
    new_cred = disp.rotate_token("conn-local")
    assert new_cred.key_id == "key-2"
    status2, body2, _, _ = signed_call(client, new_cred, clock, "POST", PATH_CLAIM, {}, nonce="nonce-rev-0002")
    assert status2 == 200
    disp.revoke_connector("conn-local")
    status3, body3, _, _ = signed_call(client, new_cred, clock, "POST", PATH_CLAIM, {}, nonce="nonce-rev-0003")
    assert status3 == 401 and body3["code"] == "CONNECTOR_REVOKED"
    assert disp.verify() == ()


def test_token_rotation_grace_window_then_expiry_and_connector_update():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred_old = register_connector(disp)
    client = make_client(disp)

    new_cred = disp.rotate_token("conn-local", grace_s=60.0)
    assert new_cred.key_id == "key-2" and new_cred.secret != cred_old.secret
    # 宽限期内旧 key 仍可验签
    st_old_ok, body_old_ok, _, _ = signed_call(client, cred_old, clock, "POST", PATH_CLAIM, {}, nonce="nonce-rot-0001")
    assert st_old_ok == 200 and body_old_ok["code"] == NO_JOB_AVAILABLE
    # 新 key 立即可用
    st_new, _, _, _ = signed_call(client, new_cred, clock, "POST", PATH_CLAIM, {}, nonce="nonce-rot-0002")
    assert st_new == 200

    # 宽限期满 → 旧 key 401 TOKEN_EXPIRED；新 key 仍可用
    clock.advance(61.0)
    st_old_expired, body_old_expired, _, _ = signed_call(client, cred_old, clock, "POST", PATH_CLAIM, {}, nonce="nonce-rot-0003")
    assert st_old_expired == 401 and body_old_expired["code"] == TOKEN_EXPIRED
    st_new2, _, _, _ = signed_call(client, new_cred, clock, "POST", PATH_CLAIM, {}, nonce="nonce-rot-0004")
    assert st_new2 == 200

    # 连接器带外交接新凭据后照常跑完整任务
    res = submit(disp, amount=1.0, key="idem-rot")
    assert res.ok
    conn = LocalConnectorRuntime(
        connector_id="conn-local",
        tenant_id="tenant-a",
        credential=cred_old,
        transport=client_transport(client),
        executor=InjectedTaskExecutor(deterministic_echo_task),
        clock=clock,
        enabled=True,
    )
    conn.update_credential(new_cred)
    run = conn.run_once(actual=0.5)
    assert run.outcome == "completed" and run.code == JOB_COMPLETED
    assert used(disp) == pytest.approx(0.5)
    assert disp.verify() == ()


def test_registry_validation_and_rotate_zero_grace_revokes_immediately():
    clock = FakeClock()
    registry = ConnectorRegistry(clock=clock)
    with pytest.raises(ConnectorRuntimeError):
        registry.register_connector("tenant-a", "conn-1", secret=b"too-short")
    with pytest.raises(ConnectorRuntimeError):
        registry.register_connector("tenant-a", "conn-1", secret="not-bytes")  # type: ignore[arg-type]
    with pytest.raises(ConnectorRuntimeError):
        registry.register_connector("tenant-a", "conn-1", secret=SECRET, capabilities=["Bad Cap"])
    cred = registry.register_connector("tenant-a", "conn-1", secret=SECRET)
    with pytest.raises(ConnectorRuntimeError) as exc:
        registry.register_connector("tenant-a", "conn-1", secret=SECRET)
    assert exc.value.code == "CONNECTOR_ALREADY_EXISTS" and exc.value.http_status == 409
    with pytest.raises(ConnectorRuntimeError):
        registry.rotate_token("conn-1", grace_s=-1.0)
    with pytest.raises(ConnectorRuntimeError) as exc2:
        registry.rotate_token("ghost-connector")
    assert exc2.value.code == "CONNECTOR_NOT_FOUND"
    new_cred = registry.rotate_token("conn-1", grace_s=0.0)
    assert new_cred.key_id == "key-2"
    assert registry.resolve("conn-1", "key-1", now=clock()) == (None, TOKEN_REVOKED)
    assert registry.resolve("conn-1", "key-2", now=clock())[0] is not None
    described = registry.describe("conn-1")
    assert "secret" not in json.dumps(described)
    assert described["current_key_id"] == "key-2"
    with pytest.raises(ConnectorRuntimeError):
        registry.revoke_token("conn-1", key_id="key-99")
    assert len(registry) == 1


def test_nonce_store_ttl_prune_and_max_entries():
    store = NonceStore(ttl_s=10.0, max_entries=3)
    assert store.consume("c1", "nonce-aaaa01", 100.0) is True
    assert store.consume("c1", "nonce-aaaa01", 105.0) is False
    assert store.consume("c2", "nonce-aaaa01", 105.0) is True  # 按连接器隔离
    assert store.consume("c1", "nonce-aaaa02", 106.0) is True
    assert store.consume("c1", "nonce-aaaa03", 107.0) is True  # 第 4 个触发容量淘汰，不抛错
    assert len(store) <= 3
    assert store.consume("c1", "nonce-aaaa01", 120.0) is True  # TTL 过期后复用


# =========================================================================== #
# 4) 租约 / 心跳 / 回收 / DLQ / 退避
# =========================================================================== #
def test_lease_timeout_reap_requeues_and_second_connector_completes():
    clock = FakeClock()
    disp = make_dispatcher(clock, max_attempts=3, lease_ttl_s=30.0, base_delay_s=2.0)
    cred = register_connector(disp)
    client = make_client(disp)
    res = submit(disp, amount=1.0, key="idem-reap")
    assert res.ok and res.job_id

    # conn-a 领单后消失（不心跳）
    st, body, _, _ = signed_call(client, cred, clock, "POST", PATH_CLAIM, {}, nonce="nonce-leap-0001")
    assert st == 200 and body["code"] == JOB_CLAIMED
    job = disp.contract.queue("tenant-a").get_job(res.job_id)
    assert job is not None and job.status == "running" and job.lease_expires_at == pytest.approx(clock() + 30.0)

    # 租约过期后心跳被拒 409 LEASE_EXPIRED
    clock.advance(31.0)
    hb_path = f"{CONNECTOR_API_PREFIX}/jobs/{res.job_id}/heartbeat"
    st_hb, body_hb, _, _ = signed_call(client, cred, clock, "POST", hb_path, {}, nonce="nonce-leap-0002")
    assert st_hb == 409 and body_hb["code"] == "LEASE_EXPIRED"

    reaped = disp.reap_expired_leases()
    assert len(reaped) == 1
    assert reaped[0]["code"] == "RETRY_SCHEDULED" and reaped[0]["retry_delay_s"] == pytest.approx(2.0)
    job = disp.contract.queue("tenant-a").get_job(res.job_id)
    assert job is not None and job.status == "queued" and job.attempts == 1 and job.lease_owner is None
    assert job.next_attempt_at == pytest.approx(clock() + 2.0)

    # 退避未到期：conn-b 领不到
    cred_b = register_connector(disp, connector_id="conn-b", secret=SECRET_B)
    conn_b = LocalConnectorRuntime(
        connector_id="conn-b",
        tenant_id="tenant-a",
        credential=cred_b,
        transport=client_transport(client),
        executor=InjectedTaskExecutor(deterministic_echo_task),
        clock=clock,
        enabled=True,
    )
    early = conn_b.run_once()
    assert early.outcome == "idle" and early.code == NO_JOB_AVAILABLE
    # 立即 reap 不会重复回收
    assert disp.reap_expired_leases() == []

    clock.advance(2.0)
    run = conn_b.run_once(actual=0.4)
    assert run.outcome == "completed" and run.code == JOB_COMPLETED
    job = disp.contract.queue("tenant-a").get_job(res.job_id)
    assert job is not None and job.status == "succeeded" and job.attempts == 2
    assert used(disp) == pytest.approx(0.4)
    assert disp.verify() == ()


def test_heartbeat_extends_lease_and_prevents_reap():
    clock = FakeClock()
    disp = make_dispatcher(clock, lease_ttl_s=30.0, max_attempts=3)
    cred = register_connector(disp)
    client = make_client(disp)
    res = submit(disp, amount=1.0, key="idem-hb")
    assert res.ok and res.job_id
    st, body, _, _ = signed_call(client, cred, clock, "POST", PATH_CLAIM, {}, nonce="nonce-hb-0001")
    assert st == 200 and body["code"] == JOB_CLAIMED
    hb_path = f"{CONNECTOR_API_PREFIX}/jobs/{res.job_id}/heartbeat"

    clock.advance(20.0)
    st1, b1, _, _ = signed_call(client, cred, clock, "POST", hb_path, {"progress": 40.0}, nonce="nonce-hb-0002")
    assert st1 == 200 and b1["code"] == "HEARTBEAT_OK" and b1["cancel_requested"] is False
    assert b1["lease_expires_at"] == pytest.approx(clock() + 30.0)
    assert b1["progress"] == pytest.approx(40.0)

    # 再前进 20s：距最初领单已 40s > 30s，但续租后仍未过期
    clock.advance(20.0)
    assert disp.reap_expired_leases() == []
    job = disp.contract.queue("tenant-a").get_job(res.job_id)
    assert job is not None and job.status == "running"

    # 继续前进到续租也过期 → 回收
    clock.advance(11.0)
    reaped = disp.reap_expired_leases()
    assert len(reaped) == 1 and reaped[0]["code"] == "RETRY_SCHEDULED"
    assert disp.verify() == ()


def test_reap_exhausted_attempts_dead_letters_and_releases_quota():
    clock = FakeClock()
    disp = make_dispatcher(clock, max_attempts=1, lease_ttl_s=10.0)
    cred = register_connector(disp)
    client = make_client(disp)
    res = submit(disp, amount=1.0, key="idem-reap-dlq")
    assert res.ok
    st, body, _, _ = signed_call(client, cred, clock, "POST", PATH_CLAIM, {}, nonce="nonce-rd-0001")
    assert st == 200 and body["code"] == JOB_CLAIMED
    clock.advance(11.0)
    reaped = disp.reap_expired_leases()
    assert len(reaped) == 1
    item = reaped[0]
    assert item["code"] == "DEAD_LETTERED" and item["dlq_id"] and item["release_entry_id"]
    job = disp.contract.queue("tenant-a").get_job(res.job_id)
    assert job is not None and job.status == "failed" and job.error_code == "MAX_ATTEMPTS_EXCEEDED"
    assert used(disp) == 0.0
    assert disp.verify() == ()


def test_fail_retryable_backoff_then_dlq_releases_quota():
    clock = FakeClock()
    disp = make_dispatcher(clock, max_attempts=2, base_delay_s=2.0, backoff_factor=2.0, lease_ttl_s=60.0)
    register_connector(disp)
    client = make_client(disp)

    def failing_task(spec: dict[str, Any], ctx: Any) -> dict[str, Any]:
        ctx.checkpoint(label="attempt", progress=10.0)
        raise ConnectorExecutionError("EXECUTION_FAILED", "simulated transient failure")

    conn = make_connector(disp, client, clock, executor=InjectedTaskExecutor(failing_task))
    res = submit(disp, amount=1.0, key="idem-fail-retry")
    assert res.ok
    run1 = conn.run_once()
    assert run1.outcome == "failed" and run1.code == "RETRY_SCHEDULED"
    assert run1.retry_delay_s == pytest.approx(2.0)
    job = disp.contract.queue("tenant-a").get_job(res.job_id)
    assert job is not None and job.status == "queued" and job.attempts == 1 and job.last_error_code == "EXECUTION_FAILED"
    assert used(disp) == pytest.approx(1.0)  # 可重试：预占保留

    # 退避未到期 → idle
    assert conn.run_once().outcome == "idle"
    clock.advance(2.0)
    run2 = conn.run_once()
    assert run2.outcome == "failed" and run2.code == "DEAD_LETTERED"
    assert run2.dlq_id and run2.release_entry_id
    job = disp.contract.queue("tenant-a").get_job(res.job_id)
    assert job is not None and job.status == "failed" and job.error_code == "MAX_ATTEMPTS_EXCEEDED" and job.attempts == 2
    assert used(disp) == 0.0
    assert disp.verify() == ()
    dlq = disp.contract.queue("tenant-a").dlq_inspect(run2.dlq_id, tenant_id="tenant-a")
    assert len(dlq) == 1 and dlq[0].source_reason == "MAX_ATTEMPTS_EXCEEDED"
    assert dlq[0].status == "pending"


def test_fail_non_retryable_poison_message_dead_letters_immediately():
    clock = FakeClock()
    disp = make_dispatcher(clock, max_attempts=5, base_delay_s=1.0)
    register_connector(disp)
    client = make_client(disp)

    def poison_task(spec: dict[str, Any], ctx: Any) -> dict[str, Any]:
        raise ConnectorExecutionError("POISON_MESSAGE", "malformed job payload")

    conn = make_connector(disp, client, clock, executor=InjectedTaskExecutor(poison_task))
    res = submit(disp, amount=1.0, key="idem-poison")
    assert res.ok
    run = conn.run_once()
    assert run.outcome == "failed" and run.code == "DEAD_LETTERED"
    assert run.dlq_id and run.release_entry_id
    job = disp.contract.queue("tenant-a").get_job(res.job_id)
    assert job is not None and job.status == "failed" and job.error_code == "POISON_MESSAGE" and job.attempts == 1
    assert used(disp) == 0.0
    assert disp.verify() == ()


def test_unknown_executor_exception_reported_as_retryable_failure():
    clock = FakeClock()
    disp = make_dispatcher(clock, max_attempts=2)
    register_connector(disp)
    client = make_client(disp)

    def exploding_task(spec: dict[str, Any], ctx: Any) -> dict[str, Any]:
        raise RuntimeError("unexpected crash")

    conn = make_connector(disp, client, clock, executor=InjectedTaskExecutor(exploding_task))
    res = submit(disp, amount=1.0, key="idem-crash")
    assert res.ok
    run = conn.run_once()
    assert run.outcome == "failed" and run.code == "RETRY_SCHEDULED"
    job = disp.contract.queue("tenant-a").get_job(res.job_id)
    assert job is not None and job.last_error_code == "EXECUTION_FAILED" and "RuntimeError" in job.last_error
    assert used(disp) == pytest.approx(1.0)
    assert disp.verify() == ()


# =========================================================================== #
# 5) 取消传播 / 幂等 / 结果完整性 / 结算 / 冲正 / 配额
# =========================================================================== #
def test_cancel_queued_job_releases_quota_immediately():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    register_connector(disp)
    client = make_client(disp)
    res = submit(disp, amount=1.0, key="idem-cancel-q")
    assert res.ok and res.job_id
    r = client.post(
        f"{CONNECTOR_API_PREFIX}/jobs/{res.job_id}/cancel",
        json={"tenant_id": "tenant-a", "actor_id": "user-editor", "role": "editor", "reason": "no longer needed"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["cancel_outcome"] == "canceled"
    assert body["release_entry_id"]
    job = disp.contract.queue("tenant-a").get_job(res.job_id)
    assert job is not None and job.status == "canceled"
    assert used(disp) == 0.0
    assert disp.verify() == ()


def test_cancel_running_job_propagates_abort_signal_and_releases_quota():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    register_connector(disp)
    client = make_client(disp)
    res = submit(disp, amount=1.0, key="idem-cancel-run")
    assert res.ok and res.job_id
    canceled_flag = {"called": False}

    def cancellable_task(spec: dict[str, Any], ctx: Any) -> dict[str, Any]:
        ctx.checkpoint(label="step-1", progress=10.0)
        # 模拟任务执行中途用户从另一侧取消（同一租户 editor 有 job:cancel 权限）
        cancel_res = disp.cancel_job(editor(), tenant_id="tenant-a", job_id=ctx.job_id, reason="user canceled mid-run")
        assert cancel_res.ok and cancel_res.cancel_outcome == "cancel_requested"
        canceled_flag["called"] = True
        # 下一次心跳应收到 cancel_requested 中止信号 → ConnectorJobCanceled → confirm-cancel
        ctx.checkpoint(label="step-2", progress=50.0)
        raise AssertionError("executor must not continue after cancel signal")  # pragma: no cover

    conn = make_connector(disp, client, clock, executor=InjectedTaskExecutor(cancellable_task))
    run = conn.run_once()
    assert canceled_flag["called"] is True
    assert run.outcome == "canceled" and run.code == JOB_CANCELED
    assert run.cancel_outcome == "canceled"
    assert run.release_entry_id
    assert "step-1" in run.steps and "step-2" in run.steps and run.steps[-1] == "cancel_confirmed"
    job = disp.contract.queue("tenant-a").get_job(res.job_id)
    assert job is not None and job.status == "canceled" and job.cancel_requested is False
    assert used(disp) == 0.0
    history = disp.contract.queue("tenant-a").cancel_history(res.job_id)
    assert any(t.outcome == "canceled" and t.to_status == "canceled" for t in history)
    assert disp.verify() == ()


def test_cancel_running_job_cancel_confirm_replay_and_not_requested_and_permissions():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = register_connector(disp)
    client = make_client(disp)
    res = submit(disp, amount=1.0, key="idem-cancel-edge")
    assert res.ok and res.job_id
    st, body, _, _ = signed_call(client, cred, clock, "POST", PATH_CLAIM, {}, nonce="nonce-ce-0001")
    assert st == 200

    # 尚未请求取消 → confirm-cancel 409 CANCEL_NOT_REQUESTED
    cc_path = f"{CONNECTOR_API_PREFIX}/jobs/{res.job_id}/cancel-confirm"
    st_cc, b_cc, _, _ = signed_call(client, cred, clock, "POST", cc_path, {}, nonce="nonce-ce-0002")
    assert st_cc == 409 and b_cc["code"] == "CANCEL_NOT_REQUESTED"

    # viewer 无权取消 → 403 PERMISSION_DENIED
    r_v = client.post(
        f"{CONNECTOR_API_PREFIX}/jobs/{res.job_id}/cancel",
        json={"tenant_id": "tenant-a", "actor_id": "user-viewer", "role": "viewer", "reason": "x"},
    )
    assert r_v.status_code == 403 and r_v.json()["code"] == "PERMISSION_DENIED"

    # editor 取消 running → cancel_requested
    r_e = client.post(
        f"{CONNECTOR_API_PREFIX}/jobs/{res.job_id}/cancel",
        json={"tenant_id": "tenant-a", "actor_id": "user-editor", "role": "editor", "reason": "stop"},
    )
    assert r_e.status_code == 200 and r_e.json()["cancel_outcome"] == "cancel_requested"
    # 已请求取消后不得 complete → 409 CANCEL_REQUESTED_CONFLICT
    complete_path = f"{CONNECTOR_API_PREFIX}/jobs/{res.job_id}/complete"
    payload = {"result": {"ok": True}, "result_sha256": hashlib.sha256(b'{"ok":true}').hexdigest(), "actual": 1.0, "execution_source": "injected_task"}
    st_c, b_c, _, _ = signed_call(client, cred, clock, "POST", complete_path, payload, nonce="nonce-ce-0003")
    assert st_c == 409 and b_c["code"] == "CANCEL_REQUESTED_CONFLICT"
    # confirm-cancel → canceled + 释放
    st_cc2, b_cc2, _, _ = signed_call(client, cred, clock, "POST", cc_path, {"reason": "worker aborted"}, nonce="nonce-ce-0004")
    assert st_cc2 == 200 and b_cc2["code"] == JOB_CANCELED and b_cc2["cancel_outcome"] == "canceled"
    assert b_cc2["release_entry_id"]
    assert used(disp) == 0.0
    # 重复 confirm-cancel → 幂等 200 replayed
    st_cc3, b_cc3, _, _ = signed_call(client, cred, clock, "POST", cc_path, {"reason": "again"}, nonce="nonce-ce-0005")
    assert st_cc3 == 200 and b_cc3["replayed"] is True
    # 终态再取消 → 409 conflict
    r_final = client.post(
        f"{CONNECTOR_API_PREFIX}/jobs/{res.job_id}/cancel",
        json={"tenant_id": "tenant-a", "actor_id": "user-editor", "role": "editor", "reason": "too late"},
    )
    assert r_final.status_code == 409 and r_final.json().get("cancel_outcome") == "conflict"
    assert disp.verify() == ()


def test_submit_idempotency_replay_and_conflict():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    register_connector(disp)
    client = make_client(disp)
    payload = {"tenant_id": "tenant-a", "project_id": "proj-one", "dimension": "exports", "amount": 1.0, "idempotency_key": "idem-api-1", "params": {"task": {"x": 1}}}
    r1 = client.post(CONNECTOR_API_PREFIX + "/jobs", json=payload)
    assert r1.status_code == 200 and r1.json()["ok"] is True
    first = r1.json()
    assert first["replayed"] is False and first["job_id"]
    assert used(disp) == pytest.approx(1.0)
    # 同键同参重放 → 同 job_id、replayed=True、只预占一次
    r2 = client.post(CONNECTOR_API_PREFIX + "/jobs", json=payload)
    assert r2.status_code == 200 and r2.json()["ok"] is True
    assert r2.json()["replayed"] is True and r2.json()["job_id"] == first["job_id"]
    assert used(disp) == pytest.approx(1.0)
    assert len(disp.contract.queue("tenant-a").jobs("tenant-a")) == 1
    # 同键异参 → 409 IDEMPOTENCY_CONFLICT，零新增预占
    changed = copy.deepcopy(payload)
    changed["params"] = {"task": {"x": 2}}
    r3 = client.post(CONNECTOR_API_PREFIX + "/jobs", json=changed)
    assert r3.status_code == 409 and r3.json()["code"] == "IDEMPOTENCY_CONFLICT"
    assert used(disp) == pytest.approx(1.0)
    assert len(disp.contract.queue("tenant-a").jobs("tenant-a")) == 1
    assert disp.verify() == ()


def test_complete_replay_idempotent_and_conflicting_payload():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = register_connector(disp)
    client = make_client(disp)
    res = submit(disp, amount=1.0, key="idem-complete-replay")
    assert res.ok
    conn = make_connector(disp, client, clock, credential=cred)
    run = conn.run_once(actual=0.5)
    assert run.outcome == "completed"
    # 取回原始结果并重放相同完成回执（新 nonce）
    stored = disp._completions[res.job_id]["result"]  # noqa: SLF001
    sha = hashlib.sha256(json.dumps(stored, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    complete_path = f"{CONNECTOR_API_PREFIX}/jobs/{res.job_id}/complete"
    payload = {"result": stored, "result_sha256": sha, "actual": 0.5, "execution_source": "injected_task"}
    st, body, _, _ = signed_call(client, cred, clock, "POST", complete_path, payload, nonce="nonce-rep-0001")
    assert st == 200 and body["ok"] is True and body["replayed"] is True
    assert body["settle_entry_id"] == run.settle_entry_id
    # 重放不同结果摘要 → 409 IDEMPOTENCY_CONFLICT，账本零变化
    payload2 = dict(payload)
    payload2["result"] = {"different": True}
    payload2["result_sha256"] = hashlib.sha256(b'{"different":true}').hexdigest()
    st2, body2, _, _ = signed_call(client, cred, clock, "POST", complete_path, payload2, nonce="nonce-rep-0002")
    assert st2 == 409 and body2["code"] == "IDEMPOTENCY_CONFLICT"
    entries = disp.contract.ledger("tenant-a").entries()
    assert [e.kind for e in entries].count("settle") == 1
    assert used(disp) == pytest.approx(0.5)
    assert disp.verify() == ()


def test_result_hash_mismatch_422_keeps_job_running_then_valid_complete_succeeds():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = register_connector(disp)
    client = make_client(disp)
    res = submit(disp, amount=1.0, key="idem-hash")
    assert res.ok
    st, body, _, _ = signed_call(client, cred, clock, "POST", PATH_CLAIM, {}, nonce="nonce-hash-0001")
    assert st == 200 and body["code"] == JOB_CLAIMED
    complete_path = f"{CONNECTOR_API_PREFIX}/jobs/{res.job_id}/complete"
    good_sha = hashlib.sha256(b'{"answer":42}').hexdigest()
    bad = {"result": {"answer": 42}, "result_sha256": "0" * 64, "actual": 0.5, "execution_source": "injected_task"}
    st_bad, body_bad, _, _ = signed_call(client, cred, clock, "POST", complete_path, bad, nonce="nonce-hash-0002")
    assert st_bad == 422 and body_bad["code"] == RESULT_HASH_MISMATCH
    job = disp.contract.queue("tenant-a").get_job(res.job_id)
    assert job is not None and job.status == "running"
    assert used(disp) == pytest.approx(1.0)
    assert [e.kind for e in disp.contract.ledger("tenant-a").entries()] == ["reserve"]
    # 缺 execution_source → 422 MISSING_EXECUTION_SOURCE
    missing = {"result": {"answer": 42}, "result_sha256": good_sha, "actual": 0.5}
    st_m, body_m, _, _ = signed_call(client, cred, clock, "POST", complete_path, missing, nonce="nonce-hash-0003")
    assert st_m == 422 and body_m["code"] == "MISSING_EXECUTION_SOURCE"
    # 正确摘要 + 执行来源 → 200 结算
    good = dict(bad)
    good["result_sha256"] = good_sha
    st_good, body_good, _, _ = signed_call(client, cred, clock, "POST", complete_path, good, nonce="nonce-hash-0004")
    assert st_good == 200 and body_good["ok"] is True and body_good["result_sha256"] == good_sha
    assert used(disp) == pytest.approx(0.5)
    assert disp.verify() == ()


def test_complete_with_actual_over_reserved_rejected_then_valid_succeeds():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = register_connector(disp)
    client = make_client(disp)
    res = submit(disp, amount=1.0, key="idem-overdraw")
    assert res.ok
    st, body, _, _ = signed_call(client, cred, clock, "POST", PATH_CLAIM, {}, nonce="nonce-od-0001")
    assert st == 200
    complete_path = f"{CONNECTOR_API_PREFIX}/jobs/{res.job_id}/complete"
    result = {"answer": "overdraw"}
    sha = hashlib.sha256(json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    over = {"result": result, "result_sha256": sha, "actual": 2.0, "execution_source": "injected_task"}
    st_o, b_o, _, _ = signed_call(client, cred, clock, "POST", complete_path, over, nonce="nonce-od-0002")
    assert st_o >= 400 and b_o["ok"] is False
    job = disp.contract.queue("tenant-a").get_job(res.job_id)
    assert job is not None and job.status == "running"
    assert used(disp) == pytest.approx(1.0)
    assert disp.verify() == ()
    ok_payload = dict(over)
    ok_payload["actual"] = 0.75
    st_ok, b_ok, _, _ = signed_call(client, cred, clock, "POST", complete_path, ok_payload, nonce="nonce-od-0003")
    assert st_ok == 200 and b_ok["ok"] is True
    assert used(disp) == pytest.approx(0.75)
    assert disp.verify() == ()


def test_reverse_settlement_owner_allowed_editor_denied_and_double_reverse_blocked():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = register_connector(disp)
    client = make_client(disp)
    res = submit(disp, amount=1.0, key="idem-reverse")
    assert res.ok
    conn = make_connector(disp, client, clock, credential=cred)
    run = conn.run_once(actual=0.5)
    assert run.outcome == "completed" and run.settle_entry_id
    assert used(disp) == pytest.approx(0.5)
    settle_id = run.settle_entry_id

    # editor 无权冲正 → 403 PERMISSION_DENIED
    r_editor = client.post(
        f"{CONNECTOR_API_PREFIX}/settlements/{settle_id}/reverse",
        json={"tenant_id": "tenant-a", "actor_id": "user-editor", "role": "editor", "idempotency_key": "rev-1", "reason": "billing error"},
    )
    assert r_editor.status_code == 403 and r_editor.json()["code"] == "PERMISSION_DENIED"
    assert used(disp) == pytest.approx(0.5)

    # owner 带原因冲正 → 200，余额回到 0
    r_owner = client.post(
        f"{CONNECTOR_API_PREFIX}/settlements/{settle_id}/reverse",
        json={"tenant_id": "tenant-a", "actor_id": "user-owner", "role": "owner", "idempotency_key": "rev-1", "reason": "billing error"},
    )
    assert r_owner.status_code == 200, r_owner.text
    body = r_owner.json()
    assert body["ok"] is True and body["reverse_entry_id"]
    assert used(disp) == 0.0
    kinds = [e.kind for e in disp.contract.ledger("tenant-a").entries()]
    assert kinds == ["reserve", "settle", "reverse"]

    # 二次冲正 → 409 ALREADY_REVERSED
    r_again = client.post(
        f"{CONNECTOR_API_PREFIX}/settlements/{settle_id}/reverse",
        json={"tenant_id": "tenant-a", "actor_id": "user-owner", "role": "owner", "idempotency_key": "rev-2", "reason": "again"},
    )
    assert r_again.status_code == 409 and r_again.json()["code"] == "ALREADY_REVERSED"
    assert used(disp) == 0.0
    assert disp.verify() == ()


def test_quota_exceeded_submit_returns_429_zero_enqueue():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    register_connector(disp)
    client = make_client(disp)
    r1 = client.post(
        CONNECTOR_API_PREFIX + "/jobs",
        json={"tenant_id": "tenant-a", "project_id": "proj-one", "dimension": "exports", "amount": 20.0, "idempotency_key": "idem-quota-1", "params": {"task": {}}},
    )
    assert r1.status_code == 200 and r1.json()["ok"] is True
    assert used(disp) == pytest.approx(20.0)
    r2 = client.post(
        CONNECTOR_API_PREFIX + "/jobs",
        json={"tenant_id": "tenant-a", "project_id": "proj-one", "dimension": "exports", "amount": 1.0, "idempotency_key": "idem-quota-2", "params": {"task": {}}},
    )
    assert r2.status_code == 429 and r2.json()["code"] == "QUOTA_EXCEEDED"
    assert used(disp) == pytest.approx(20.0)
    assert len(disp.contract.queue("tenant-a").jobs("tenant-a")) == 1
    assert disp.verify() == ()


def test_capability_routing_and_lease_owner_mismatch_and_progress_validation():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    register_connector(disp, connector_id="conn-echo", capabilities=("echo",))
    register_connector(disp, connector_id="conn-box", secret=SECRET_B, capabilities=("build123d_box",))
    client = make_client(disp)
    res_box = submit(
        disp,
        key="idem-cap-box",
        params={"required_capability": "build123d_box", "task": {"length_mm": 10.0, "width_mm": 10.0, "height_mm": 10.0}},
    )
    res_echo = submit(disp, key="idem-cap-echo", params={"required_capability": "echo", "task": {"v": 1}})
    assert res_box.ok and res_echo.ok

    cred_echo = disp.registry.get_credential("conn-echo")
    cred_box = disp.registry.get_credential("conn-box")
    assert cred_echo is not None and cred_box is not None
    # 只要 echo 能力的连接器等不到 build123d_box 任务（除非指定 job_id 强领由能力过滤不参与）
    st_e, b_e, _, _ = signed_call(client, cred_echo, clock, "POST", PATH_CLAIM, {}, nonce="nonce-cap-0001")
    assert st_e == 200 and b_e["code"] == JOB_CLAIMED and b_e["job"]["job_id"] == res_echo.job_id

    # 另一连接器（conn-box）心跳 / 完成别人租约 → 409 LEASE_OWNER_MISMATCH
    hb_path = f"{CONNECTOR_API_PREFIX}/jobs/{res_echo.job_id}/heartbeat"
    st_hb, b_hb, _, _ = signed_call(client, cred_box, clock, "POST", hb_path, {"progress": 5.0}, nonce="nonce-cap-0002")
    assert st_hb == 409 and b_hb["code"] == "LEASE_OWNER_MISMATCH"
    complete_path = f"{CONNECTOR_API_PREFIX}/jobs/{res_echo.job_id}/complete"
    st_c, b_c, _, _ = signed_call(
        client, cred_box, clock, "POST", complete_path, {"result": {}, "result_sha256": hashlib.sha256(b"{}").hexdigest(), "actual": 1.0, "execution_source": "injected_task"}, nonce="nonce-cap-0003"
    )
    assert st_c == 409 and b_c["code"] == "LEASE_OWNER_MISMATCH"

    # 进度值越界 / 非数值 → 422
    st_p1, b_p1, _, _ = signed_call(client, cred_echo, clock, "POST", hb_path, {"progress": 150.0}, nonce="nonce-cap-0004")
    assert st_p1 == 422 and b_p1["code"] == "INVALID_REQUEST"
    st_p2, b_p2, _, _ = signed_call(client, cred_echo, clock, "POST", hb_path, {"progress": "half"}, nonce="nonce-cap-0005")
    assert st_p2 == 422 and b_p2["code"] == "INVALID_REQUEST"

    # conn-echo 完成自己的任务；conn-box 领走 build123d_box 任务
    conn_echo = LocalConnectorRuntime(
        connector_id="conn-echo",
        tenant_id="tenant-a",
        credential=cred_echo,
        transport=client_transport(client),
        executor=InjectedTaskExecutor(deterministic_echo_task),
        clock=clock,
        enabled=True,
    )
    # 注意 conn-echo 刚领过 res_echo 的租约；现在它还能领第二个（此处已无合适任务，先完成不了因为租约已在本连接器且未执行）
    # 直接让 conn-box 跑它自己的任务
    res2 = submit(disp, amount=1.0, key="idem-cap-box-2", params={"required_capability": "build123d_box", "task": {"length_mm": 10.0, "width_mm": 10.0, "height_mm": 10.0}})
    assert res2.ok
    conn_box = LocalConnectorRuntime(
        connector_id="conn-box",
        tenant_id="tenant-a",
        credential=cred_box,
        transport=client_transport(client),
        executor=InjectedTaskExecutor(deterministic_echo_task),
        clock=clock,
        enabled=True,
    )
    run_box = conn_box.run_once()
    assert run_box.outcome == "completed" and run_box.job_id in {res_box.job_id, res2.job_id}
    run_box2 = conn_box.run_once()
    assert run_box2.outcome == "completed" and run_box2.job_id in {res_box.job_id, res2.job_id}
    assert run_box2.job_id != run_box.job_id
    assert disp.verify() == ()
    assert conn_echo.status()["real_cloud_connected"] is False


# =========================================================================== #
# 6) API 路由全测 / 错误信封 / 轮换吊销路由
# =========================================================================== #
def test_api_routes_sweep_and_error_envelopes():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = register_connector(disp)
    client = make_client(disp)

    assert client.get(CONNECTOR_API_PREFIX + "/status").status_code == 200
    rv = client.get(CONNECTOR_API_PREFIX + "/audit/verify")
    assert rv.status_code == 200 and rv.json()["ok"] is True and rv.json()["audit_chain_ok"] is True

    rc = client.get(CONNECTOR_API_PREFIX + "/connectors")
    assert rc.status_code == 200 and len(rc.json()["connectors"]) == 1
    assert "secret" not in json.dumps(rc.json())
    rd = client.get(CONNECTOR_API_PREFIX + "/connectors/conn-local")
    assert rd.status_code == 200 and rd.json()["connector"]["tenant_id"] == "tenant-a"
    assert client.get(CONNECTOR_API_PREFIX + "/connectors/ghost-conn").status_code == 404

    # 提交：非法 JSON / 缺 tenant / 非法角色
    assert client.post(CONNECTOR_API_PREFIX + "/jobs", content=b"{not-json").status_code == 422
    assert client.post(CONNECTOR_API_PREFIX + "/jobs", json={"project_id": "p", "dimension": "exports", "amount": 1, "idempotency_key": "k"}).status_code == 422
    bad_role = client.post(
        CONNECTOR_API_PREFIX + "/jobs",
        json={"tenant_id": "tenant-a", "project_id": "proj-one", "dimension": "exports", "amount": 1.0, "idempotency_key": "k-role", "role": "wizard"},
    )
    assert bad_role.status_code == 422

    # 正常提交 → 查询（缺 tenant_id 422 / 不存在 404 / 存在 200）
    ok = client.post(
        CONNECTOR_API_PREFIX + "/jobs",
        json={"tenant_id": "tenant-a", "project_id": "proj-one", "dimension": "exports", "amount": 1.0, "idempotency_key": "k-ok", "params": {"task": {"a": 1}}},
    )
    assert ok.status_code == 200
    job_id = ok.json()["job_id"]
    assert client.get(f"{CONNECTOR_API_PREFIX}/jobs/{job_id}").status_code == 422
    assert client.get(f"{CONNECTOR_API_PREFIX}/jobs/{job_id}?tenant_id=tenant-ghost").status_code == 404
    got = client.get(f"{CONNECTOR_API_PREFIX}/jobs/{job_id}?tenant_id=tenant-a")
    assert got.status_code == 200 and got.json()["job"]["status"] == "queued"

    # 连接器端点：未签名一律 401；签名路径不符（用错 path 签名）→ 401
    assert client.post(PATH_CLAIM, content=b"{}").status_code == 401
    wrong_path_headers = build_signed_headers(cred, method="POST", path="/api/v2/connector/jobs/claim", body=b"{}", timestamp=int(clock()), nonce="nonce-sweep-01")
    assert client.post(PATH_CLAIM, headers=wrong_path_headers, content=b"{}").status_code == 200  # 正确 path
    wrong_headers = build_signed_headers(cred, method="POST", path="/api/v2/connector/jobs/other", body=b"{}", timestamp=int(clock()), nonce="nonce-sweep-02")
    assert client.post(PATH_CLAIM, headers=wrong_headers, content=b"{}").status_code == 401

    # 任务租走后：progress、fail、cancel-confirm 路由都可达
    # job 已被上面的 claim 领走（conn-local）
    prog_path = f"{CONNECTOR_API_PREFIX}/jobs/{job_id}/progress"
    st_p, b_p, _, _ = signed_call(client, cred, clock, "POST", prog_path, {"progress": 33.0}, nonce="nonce-sweep-03")
    assert st_p == 200 and b_p["code"] == "HEARTBEAT_OK" and b_p["progress"] == pytest.approx(33.0)

    # 取消 → confirm-cancel → 释放
    r_c = client.post(
        f"{CONNECTOR_API_PREFIX}/jobs/{job_id}/cancel",
        json={"tenant_id": "tenant-a", "actor_id": "user-editor", "role": "editor", "reason": "sweep"},
    )
    assert r_c.status_code == 200 and r_c.json()["cancel_outcome"] == "cancel_requested"
    cc_path = f"{CONNECTOR_API_PREFIX}/jobs/{job_id}/cancel-confirm"
    st_cc, b_cc, _, _ = signed_call(client, cred, clock, "POST", cc_path, {"reason": "abort"}, nonce="nonce-sweep-04")
    assert st_cc == 200 and b_cc["cancel_outcome"] == "canceled"
    assert used(disp) == 0.0

    # 第二单：fail 路由（POISON_MESSAGE → DLQ）
    ok2 = client.post(
        CONNECTOR_API_PREFIX + "/jobs",
        json={"tenant_id": "tenant-a", "project_id": "proj-one", "dimension": "exports", "amount": 1.0, "idempotency_key": "k-ok-2", "params": {"task": {}}},
    )
    job2 = ok2.json()["job_id"]
    st_cl, b_cl, _, _ = signed_call(client, cred, clock, "POST", PATH_CLAIM, {}, nonce="nonce-sweep-05")
    assert st_cl == 200 and b_cl["job"]["job_id"] == job2
    fail_path = f"{CONNECTOR_API_PREFIX}/jobs/{job2}/fail"
    st_f, b_f, _, _ = signed_call(client, cred, clock, "POST", fail_path, {"error_code": "POISON_MESSAGE", "last_error": "bad payload"}, nonce="nonce-sweep-06")
    assert st_f == 200 and b_f["code"] == "DEAD_LETTERED" and b_f["dlq_id"]
    assert used(disp) == 0.0

    # 维护路由
    reap = client.post(CONNECTOR_API_PREFIX + "/maintenance/reap-leases")
    assert reap.status_code == 200 and reap.json()["ok"] is True and reap.json()["reaped"] == []
    assert disp.verify() == ()


def test_api_rotate_and_revoke_token_routes_flow():
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred_old = register_connector(disp)
    client = make_client(disp)

    r_rot = client.post(CONNECTOR_API_PREFIX + "/connectors/conn-local/rotate-token", json={"grace_s": 30.0})
    assert r_rot.status_code == 200, r_rot.text
    body = r_rot.json()
    handoff = body["credential"]
    assert handoff["key_id"] == "key-2" and handoff["ephemeral_loopback_only"] is True
    assert len(handoff["secret_hex"]) == 64
    cred_new = ConnectorCredential(
        connector_id=handoff["connector_id"], tenant_id=handoff["tenant_id"], key_id=handoff["key_id"], secret=bytes.fromhex(handoff["secret_hex"])
    )
    # 新 key 领单成功
    st_new, b_new, _, _ = signed_call(client, cred_new, clock, "POST", PATH_CLAIM, {}, nonce="nonce-route-01")
    assert st_new == 200

    # 撤销新 key → 401 TOKEN_REVOKED
    r_rev = client.post(CONNECTOR_API_PREFIX + "/connectors/conn-local/revoke-token", json={})
    assert r_rev.status_code == 200 and r_rev.json()["connector"]["current_key"]["revoked"] is True
    st_rev, b_rev, _, _ = signed_call(client, cred_new, clock, "POST", PATH_CLAIM, {}, nonce="nonce-route-02")
    assert st_rev == 401 and b_rev["code"] == TOKEN_REVOKED

    # 旧 key 仍在宽限期（30s 内）→ 200
    st_old, _, _, _ = signed_call(client, cred_old, clock, "POST", PATH_CLAIM, {}, nonce="nonce-route-03")
    assert st_old == 200
    # 过了宽限期 → 401 TOKEN_EXPIRED
    clock.advance(31.0)
    st_old2, b_old2, _, _ = signed_call(client, cred_old, clock, "POST", PATH_CLAIM, {}, nonce="nonce-route-04")
    assert st_old2 == 401 and b_old2["code"] == TOKEN_EXPIRED

    # 整连接器吊销路由
    r_rc = client.post(CONNECTOR_API_PREFIX + "/connectors/conn-local/revoke-token", json={"revoke_connector": True})
    assert r_rc.status_code == 200 and r_rc.json()["connector"]["revoked"] is True
    st_rc, b_rc, _, _ = signed_call(client, cred_old, clock, "POST", PATH_CLAIM, {}, nonce="nonce-route-05")
    assert st_rc == 401 and b_rc["code"] == "CONNECTOR_REVOKED"
    assert client.post(CONNECTOR_API_PREFIX + "/connectors/ghost-conn/rotate-token", json={}).status_code == 404
    assert disp.verify() == ()


def test_router_factory_is_independent_and_route_table_complete():
    disp = CloudJobDispatcher(clock=FakeClock())
    router = build_connector_router(disp)
    paths = {(route.path, tuple(sorted(getattr(route, "methods", set())))) for route in router.routes}
    expected = {
        (CONNECTOR_API_PREFIX + "/status", ("GET",)),
        (CONNECTOR_API_PREFIX + "/audit/verify", ("GET",)),
        (CONNECTOR_API_PREFIX + "/connectors", ("GET",)),
        (CONNECTOR_API_PREFIX + "/connectors/{connector_id}", ("GET",)),
        (CONNECTOR_API_PREFIX + "/connectors/{connector_id}/rotate-token", ("POST",)),
        (CONNECTOR_API_PREFIX + "/connectors/{connector_id}/revoke-token", ("POST",)),
        (CONNECTOR_API_PREFIX + "/jobs", ("POST",)),
        (CONNECTOR_API_PREFIX + "/jobs/claim", ("POST",)),
        (CONNECTOR_API_PREFIX + "/jobs/{job_id}", ("GET",)),
        (CONNECTOR_API_PREFIX + "/jobs/{job_id}/cancel", ("POST",)),
        (CONNECTOR_API_PREFIX + "/settlements/{settle_entry_id}/reverse", ("POST",)),
        (CONNECTOR_API_PREFIX + "/maintenance/reap-leases", ("POST",)),
        (CONNECTOR_API_PREFIX + "/jobs/{job_id}/heartbeat", ("POST",)),
        (CONNECTOR_API_PREFIX + "/jobs/{job_id}/progress", ("POST",)),
        (CONNECTOR_API_PREFIX + "/jobs/{job_id}/complete", ("POST",)),
        (CONNECTOR_API_PREFIX + "/jobs/{job_id}/fail", ("POST",)),
        (CONNECTOR_API_PREFIX + "/jobs/{job_id}/cancel-confirm", ("POST",)),
    }
    assert expected.issubset(paths)
    # 错误码表与 HTTP 映射自洽
    for code, status in CONNECTOR_ERROR_HTTP.items():
        assert 200 <= status <= 599 and isinstance(code, str) and code
    assert CONNECTOR_ERROR_HTTP[SIGNATURE_INVALID] == 401
    assert CONNECTOR_ERROR_HTTP[NONCE_REPLAYED] == 409
    assert CONNECTOR_ERROR_HTTP[CROSS_TENANT_DENIED] == 403
    assert CONNECTOR_ERROR_HTTP[RESULT_HASH_MISMATCH] == 422


# =========================================================================== #
# 7) 零新依赖 / 零外呼 / 文件卫生 / 受保护文件 / 文档
# =========================================================================== #
def test_new_modules_zero_new_dependencies_and_no_external_network():
    connector_allowed = {
        "__future__",
        "copy",
        "dataclasses",
        "datetime",
        "hashlib",
        "hmac",
        "http",
        "json",
        "math",
        "os",
        "re",
        "secrets",
        "tempfile",
        "threading",
        "time",
        "typing",
        "urllib",
        "build123d",
        "ais",
    }
    api_allowed = {
        "__future__",
        "json",
        "typing",
        "fastapi",
        "starlette",
        "pydantic",
        "ais",
    }
    forbidden = {"requests", "httpx", "aiohttp", "urllib3", "boto3", "socket.io", "websockets", "redis", "sqlalchemy"}
    loopback_allowed = {"__future__", "http", "json", "re", "threading", "typing", "urllib", "ais"}
    executor_allowed = {"__future__", "math", "os", "tempfile", "typing", "build123d", "ais"}
    for rel, allowed in (
        ("ais/cloud/connector_runtime.py", connector_allowed),
        ("ais/connector_loopback.py", loopback_allowed),
        ("ais/connector_executors.py", executor_allowed),
        ("ais/api_connector.py", api_allowed),
    ):
        path = REPO_ROOT / rel
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                assert name not in forbidden, f"{rel} imports forbidden dependency {name}"
                assert name in allowed, f"{rel} imports unexpected top-level module {name}"

    # 零外呼：拦截所有 socket.connect 后，TestClient 路由全流程（进程内 ASGI）仍可完成
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = register_connector(disp)
    client = make_client(disp)
    res = submit(disp, amount=1.0, key="idem-offline")
    conn = LocalConnectorRuntime(
        connector_id="conn-local",
        tenant_id="tenant-a",
        credential=cred,
        transport=client_transport(client),
        executor=InjectedTaskExecutor(deterministic_echo_task),
        clock=clock,
        enabled=True,
    )
    connects: list[Any] = []
    real_connect = socket.socket.connect

    def blocked_connect(self, address):  # type: ignore[no-untyped-def]
        connects.append(address)
        raise AssertionError(f"outbound network connect attempted during offline C7 flow: {address!r}")

    socket.socket.connect = blocked_connect  # type: ignore[method-assign]
    try:
        run = conn.run_once(actual=0.5)
    finally:
        socket.socket.connect = real_connect  # type: ignore[method-assign]
    assert run.outcome == "completed" and res.ok
    assert connects == []
    assert disp.verify() == ()


def test_new_files_have_no_local_paths_or_secrets():
    files = [
        REPO_ROOT / "ais" / "cloud" / "connector_runtime.py",
        REPO_ROOT / "ais" / "connector_loopback.py",
        REPO_ROOT / "ais" / "connector_executors.py",
        REPO_ROOT / "ais" / "api_connector.py",
        REPO_ROOT / "tests" / "unit" / "test_c7_connector_cloud_runtime.py",
        REPO_ROOT / "docs" / "C7_CONNECTOR_AND_CLOUD_READINESS.md",
    ]
    forbidden_literals = [
        "/work" + "space",
        "/ho" + "me/",
        "/Us" + "ers/",
        ".scra" + "tch",
        "C:\\Us" + "ers",
        "/ro" + "ot/",
        "/tm" + "p/",
    ]
    secret_re = re.compile(r"(sk-[A-Za-z0-9]{12,}|Bearer\s+[A-Za-z0-9._-]{12,}|AIza[0-9A-Za-z_-]{20,})")
    for path in files:
        text = path.read_text(encoding="utf-8")
        for bad in forbidden_literals:
            assert bad not in text, f"{path.name} contains forbidden local path marker {bad!r}"
        assert not secret_re.search(text), f"{path.name} contains a secret-like token"


def test_protected_files_and_server_py_zero_byte_diff():
    try:
        which = subprocess.run(
            ["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20
        )
    except Exception:  # pragma: no cover
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")
    # 11 个受保护文件相对原基线 6412999 必须严格 0 字节。
    diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", *PROTECTED_FILES],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"C7 must leave protected files byte-identical: {diff.stdout}"
    # C5 + C6 + C7 在 ais/server.py 只新增 9 行挂载 /api/v2/engines/*、/api/v2/projects/*、/api/v2/connector/*
    # （每棒 1 import + 1 注释 + 1 include_router = 3 行）；
    # 按 #606/#608/#609 同口径：server.py 单列为「只增不删、最多 +9 行」。
    server_diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", "ais/server.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert server_diff.returncode == 0, server_diff.stderr
    if server_diff.stdout.strip():
        added_s, deleted_s, _rest = server_diff.stdout.strip().split("\t", 2)
        assert int(deleted_s) == 0, f"ais/server.py deleted lines vs {BASE_COMMIT}: {server_diff.stdout}"
        assert int(added_s) <= 9, f"ais/server.py added more than the allowed 9 mount lines (C5 + C6 + C7): {server_diff.stdout}"
    status = subprocess.run(
        ["git", "status", "--porcelain", "--", *PROTECTED_FILES, "ais/server.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert status.returncode == 0 and status.stdout.strip() == "", status.stdout


def test_readiness_document_is_honest_and_covers_c1_to_c7_closeout():
    doc = (REPO_ROOT / "docs" / "C7_CONNECTOR_AND_CLOUD_READINESS.md").read_text(encoding="utf-8")
    for token in (
        "C1",
        "C2",
        "C3",
        "C4",
        "C5",
        "C6",
        "C7",
        "C1 → C7",
        "real_cloud_connected=false",
        "real_cad_connected=false",
        "127.0.0.1",
        "HMAC-SHA256",
        "nonce",
        "build123d_deterministic_part",
        "injected_task",
        "SolidWorks",
        "AutoCAD",
        "KMS",
        "TLS",
        "PostgreSQL",
        "未执行",
        "PHASE5_CONTRACT_FREEZE",
    ):
        assert token in doc, f"readiness doc missing required token: {token}"
    assert "真实云" in doc and "不画饼" in doc or "不假装" in doc


def test_progress_md_top_line_mentions_c7_without_local_paths():
    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8")
    head = progress.split("\n\n---\n\n", 1)[-1][:14000]
    assert "C7" in head
    c7_lines = [line for line in progress.splitlines() if line.startswith("- **C7")]
    assert len(c7_lines) == 1
    line = c7_lines[0]
    for bad in ("/work" + "space", "/ho" + "me/", "/Us" + "ers/", ".scra" + "tch", "C:\\Us" + "ers", "/ro" + "ot/", "/tm" + "p/"):
        assert bad not in line
    for token in ("feat/c7-connector-and-cloud-pipeline", "connector_runtime.py", "api_connector.py", "C7_CONNECTOR_AND_CLOUD_READINESS.md"):
        assert token in line


def test_verify_signed_request_direct_unit():
    clock = FakeClock()
    registry = ConnectorRegistry(clock=clock)
    cred = registry.register_connector("tenant-a", "conn-local", secret=SECRET)
    store = NonceStore(ttl_s=600.0)
    body = b'{"hello":"world"}'
    headers = build_signed_headers(cred, method="POST", path=PATH_CLAIM, body=body, timestamp=int(clock()), nonce="nonce-unit-0001")
    result = verify_signed_request(
        method="POST", path=PATH_CLAIM, headers=headers, body=body, registry=registry, nonce_store=store, now=clock(), skew_seconds=300.0
    )
    assert result.ok is True and result.connector_id == "conn-local" and result.tenant_id == "tenant-a"
    assert result.key_id == "key-1" and result.capabilities == tuple(sorted(DEFAULT_CAPABILITIES))
    # 相同请求（相同 nonce）重放被拒
    replay = verify_signed_request(
        method="POST", path=PATH_CLAIM, headers=headers, body=body, registry=registry, nonce_store=store, now=clock(), skew_seconds=300.0
    )
    assert replay.ok is False and replay.code == NONCE_REPLAYED and replay.http_status == 409
    # 大小写不敏感的头名
    lower_headers = {k.lower(): v for k, v in headers.items()}
    headers2 = build_signed_headers(cred, method="POST", path=PATH_CLAIM, body=body, timestamp=int(clock()), nonce="nonce-unit-0002")
    result2 = verify_signed_request(
        method="POST", path=PATH_CLAIM, headers={k.lower(): v for k, v in headers2.items()}, body=body, registry=registry, nonce_store=store, now=clock(), skew_seconds=300.0
    )
    assert result2.ok is True and lower_headers
    # 签名只对声明的 method/path 生效
    result3 = verify_signed_request(
        method="GET", path=PATH_CLAIM, headers=headers2, body=body, registry=registry, nonce_store=store, now=clock(), skew_seconds=300.0
    )
    assert result3.ok is False and result3.code == SIGNATURE_INVALID
