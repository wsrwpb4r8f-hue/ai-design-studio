"""C7：本地连接器 ↔ 云端任务队列/Worker 真协议闭环（纯 stdlib、仅内存 + 127.0.0.1 回环）。

⚠️ 性质声明（与 ``ais/cloud`` Phase 5 各棒一致，**诚实、fail-closed**）
--------------------------------------------------------------------------
* **纯本地闭环原型**：本模块只复用既有 Phase 5 契约（``CloudServiceContract`` /
  ``QuotaLedger`` / ``QueueContract`` / ``AuditSink``），**不修改**任何既有契约模块、
  三份冻结 Schema（``cloud_contract.v1 / v1_1 / v1_2.schema.json``）或 ``ais/server.py``。
* **不假装连上了真实云或真实 CAD**：``LocalConnectorRuntime`` 默认
  ``enabled=False``、``real_cloud_connected=False``、``real_cad_connected=False``；
  即使通过 127.0.0.1 回环跑通任务，也只是本地环回演示，不是生产云、不是真机 SolidWorks /
  AutoCAD COM 桥接。只有显式 ``enabled=True`` 并注入回环传输与执行器才会收发请求。
* **零外部服务 / 零域名 / 零付款 / 零真实密钥**：所有 HMAC-SHA256 密钥都是进程内
  临时随机字节（测试可注入确定性测试值），从不落盘、不进审计、不进日志；回环服务端与
  客户端只允许绑定 / 连接 ``127.0.0.1``。

模块内容
--------
1. **请求签名协议（HMAC-SHA256）**
   * 签名头：``X-AIS-Connector-Id`` / ``X-AIS-Tenant-Id`` / ``X-AIS-Key-Id`` /
     ``X-AIS-Timestamp`` / ``X-AIS-Nonce`` / ``X-AIS-Signature``。
   * 规范化签名串：``METHOD\\nPATH\\nCONNECTOR_ID\\nTENANT_ID\\nKEY_ID\\nTIMESTAMP\\nNONCE\\nSHA256(body)``，
     用连接器当前密钥做 HMAC-SHA256，恒时比较。
   * 校验顺序：头齐全 → 注册表解析（未知连接器 / 吊销 / 未知 key / 吊销 key / 轮换过期）
     → 租户绑定一致（否则 403）→ 时间戳漂移窗口（默认 ±300 s，越界 401）→ 签名
     （不符 401）→ nonce 一次性消费（重放 409，仅在签名通过后才消费，防未认证攻击者
     污染 nonce 表）。
2. **令牌轮换与吊销**
   * ``ConnectorRegistry.rotate_token(connector_id, grace_s=0)``：生成新 ``key-N``，
     旧 key 在 ``grace_s`` 宽限期内仍可验签（< grace 窗口），宽限期满后 401
     ``TOKEN_EXPIRED``；``grace_s=0`` 时旧 key 即刻吊销。
   * ``revoke_token`` / ``revoke_connector``：吊销单个 key 或整个连接器 → 401。
3. **云端调度器 ``CloudJobDispatcher``**
   * 复用 ``CloudServiceContract``：提交走 ``submit_job``（RBAC + 配额预占 + 入队 +
     幂等键），领单走 ``lease_job`` → ``start_job``，完成走 ``complete_job``（结算），
     失败走 ``fail_job``（指数退避 / 不可重试 / 重试耗尽进 DLQ 自动释放），取消走
     ``cancel_job`` / ``confirm_cancel_job``，冲正走 ``reverse_settlement``。
   * **心跳 / 租约**：``heartbeat`` 校验租约归属并续租（``now + lease_ttl_s``），
     同时回传 ``cancel_requested`` 中止信号与记录进度；无心跳则
     ``reap_expired_leases()`` 回收：可重试 → 退避重新入队，重试耗尽 → DLQ + 释放，
     已请求取消 → 直接 canceled + 释放。
     （既有冻结的 ``QueueContract`` 没有公开续租方法，本模块只在 ``queue._lock`` 下用
     ``dataclasses.replace`` 更新 ``lease_expires_at``，不改变任何既有契约语义。）
   * **幂等**：提交同键同参 → 重放同任务且只预占一次；同键异参 → 409；完成回执重放
     同结果摘要 → 200 ``replayed=True``，摘要不同 → 409。
   * **结果完整性**：连接器上报规范化 JSON 结果的 SHA-256，调度器独立重算比对，
     不一致 422 ``RESULT_HASH_MISMATCH``（零结算、任务保持 running），并记录
     ``execution_source``（如 ``injected_task`` / ``build123d_deterministic_part``）。
   * **审计**：所有签名拒绝 / 跨租户 / 领单 / 心跳 / 完成 / 失败 / 回收 / 轮换 / 吊销都
     写 ``AuditSink`` 哈希链（不写密钥）；``verify()`` 返回账本不变量 + 审计链违规元组
     （空元组 = 全部成立）。
4. **连接器端 ``LocalConnectorRuntime``**
   * 默认禁用：``enabled=False`` 时 ``run_once()`` 直接返回 403 ``CONNECTOR_DISABLED``，
     **零传输调用**。
   * 流程：签名领单 → 心跳（进度）→ 执行器（注入任务或真实 ``build123d`` 确定性小件）
     → 结果 SHA-256 + 执行来源上报 → 云端验签结算 + 审计哈希链。
   * 取消传播：执行器通过 ``ExecutionContext.checkpoint()`` / ``report_progress()`` 定期
     心跳；收到 ``cancel_requested`` 抛 ``ConnectorJobCanceled`` → 连接器自动调用
     ``cancel-confirm`` 确认取消并触发云端释放预占。
   * 失败：执行器抛 ``ConnectorExecutionError(code, message)`` 或任意异常 → 上报
     ``fail``（可重试错误走退避，``POISON_MESSAGE`` 等不可重试错误直接进 DLQ）。
5. **真回环 HTTP（仅 127.0.0.1，位于独立模块 ``ais/connector_loopback.py``）**
   * ``LoopbackConnectorServer``：纯 stdlib ``http.server.ThreadingHTTPServer`` 绑定
     ``127.0.0.1:0``（随机端口），把连接器侧签名路由到 ``CloudJobDispatcher``；
   * ``LoopbackHttpTransport``：纯 stdlib ``http.client`` 客户端，构造时强制
     ``host == "127.0.0.1"``（其他地址 403 ``BIND_ADDRESS_NOT_ALLOWED``）。
   * 拆到 ``ais/cloud`` 包外是为了保住 Phase 5 冻结边界：``ais/cloud/*.py`` 不导入
     http / socket / urllib；FastAPI 路由工厂在 ``ais/api_connector.py``
     （``TestClient`` 可测，不挂 ``ais/server.py``）。

执行来源（``execution_source``）诚实标注
----------------------------------------
* ``injected_task``：注入的确定性任务（如 ``deterministic_echo_task``），不是 CAD 建模；
* ``build123d_deterministic_part``：仓内既有 ``build123d`` 真实小件（长方体）建模 +
  STEP 导出，只在本机 Python 进程内执行，**不是** SolidWorks / AutoCAD，**不是**真云。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping

from ais.cloud.models import (
    ID_PATTERN,
    CloudContractError,
    Principal,
    Role,
)
from ais.cloud.observability import AuditSink
from ais.cloud.queue_contract import QueuePolicy
from ais.cloud.service_contract import CloudServiceContract, ServiceCallResult

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #
CONNECTOR_RUNTIME_VERSION = "connector.v1"
CONNECTOR_WIRE_VERSION = "connector-wire.v1"
SIGNATURE_ALGORITHM = "HMAC-SHA256"

LOOPBACK_HOST = "127.0.0.1"
DEFAULT_SKEW_SECONDS = 300.0
DEFAULT_NONCE_TTL_SECONDS = 600.0
MIN_SECRET_BYTES = 16
MAX_SECRET_BYTES = 256
NONCE_PATTERN = r"^[A-Za-z0-9_-]{8,64}$"
SIGNATURE_PATTERN = r"^[0-9a-f]{64}$"
KEY_ID_PATTERN = r"^key-[1-9][0-9]{0,5}$"
_HEX64_RE = re.compile(SIGNATURE_PATTERN)
_NONCE_RE = re.compile(NONCE_PATTERN)
_ID_RE = re.compile(ID_PATTERN)

HDR_CONNECTOR_ID = "X-AIS-Connector-Id"
HDR_TENANT_ID = "X-AIS-Tenant-Id"
HDR_KEY_ID = "X-AIS-Key-Id"
HDR_TIMESTAMP = "X-AIS-Timestamp"
HDR_NONCE = "X-AIS-Nonce"
HDR_SIGNATURE = "X-AIS-Signature"
REQUIRED_HEADERS: tuple[str, ...] = (
    HDR_CONNECTOR_ID,
    HDR_TENANT_ID,
    HDR_KEY_ID,
    HDR_TIMESTAMP,
    HDR_NONCE,
    HDR_SIGNATURE,
)

# 连接器路由路径（api_connector.py 与回环服务端共用；签名覆盖实际 path）
API_PREFIX = "/api/v2/connector"
PATH_CLAIM = API_PREFIX + "/jobs/claim"
PATH_JOB_HEARTBEAT = API_PREFIX + "/jobs/{job_id}/heartbeat"
PATH_JOB_PROGRESS = API_PREFIX + "/jobs/{job_id}/progress"
PATH_JOB_COMPLETE = API_PREFIX + "/jobs/{job_id}/complete"
PATH_JOB_FAIL = API_PREFIX + "/jobs/{job_id}/fail"
PATH_JOB_CANCEL_CONFIRM = API_PREFIX + "/jobs/{job_id}/cancel-confirm"

# 结果码 / HTTP 状态
CONNECTOR_OK = "OK"
CONNECTOR_DISABLED = "CONNECTOR_DISABLED"
CONNECTOR_NO_TRANSPORT = "CONNECTOR_NO_TRANSPORT"
CONNECTOR_NO_CREDENTIAL = "CONNECTOR_NO_CREDENTIAL"
AUTH_HEADERS_MISSING = "AUTH_HEADERS_MISSING"
INVALID_TIMESTAMP = "INVALID_TIMESTAMP"
TIMESTAMP_OUT_OF_WINDOW = "TIMESTAMP_OUT_OF_WINDOW"
INVALID_NONCE = "INVALID_NONCE"
UNKNOWN_CONNECTOR = "UNKNOWN_CONNECTOR"
CONNECTOR_REVOKED = "CONNECTOR_REVOKED"
UNKNOWN_KEY = "UNKNOWN_KEY"
TOKEN_REVOKED = "TOKEN_REVOKED"
TOKEN_EXPIRED = "TOKEN_EXPIRED"
SIGNATURE_INVALID = "SIGNATURE_INVALID"
NONCE_REPLAYED = "NONCE_REPLAYED"
CROSS_TENANT_DENIED = "CROSS_TENANT_DENIED"
JOB_NOT_FOUND = "JOB_NOT_FOUND"
CONNECTOR_INVALID_STATE = "INVALID_STATE"
CONNECTOR_LEASE_OWNER_MISMATCH = "LEASE_OWNER_MISMATCH"
CONNECTOR_LEASE_EXPIRED = "LEASE_EXPIRED"
CANCEL_REQUESTED_CONFLICT = "CANCEL_REQUESTED_CONFLICT"
CANCEL_NOT_REQUESTED = "CANCEL_NOT_REQUESTED"
RESULT_HASH_MISMATCH = "RESULT_HASH_MISMATCH"
MISSING_EXECUTION_SOURCE = "MISSING_EXECUTION_SOURCE"
INVALID_REQUEST = "INVALID_REQUEST"
CONNECTOR_IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
NO_JOB_AVAILABLE = "NO_JOB_AVAILABLE"
JOB_CLAIMED = "JOB_CLAIMED"
HEARTBEAT_OK = "HEARTBEAT_OK"
JOB_COMPLETED = "JOB_COMPLETED"
JOB_FAILED = "JOB_FAILED"
JOB_CANCELED = "JOB_CANCELED"
CONNECTOR_ALREADY_EXISTS = "CONNECTOR_ALREADY_EXISTS"
CONNECTOR_NOT_FOUND = "CONNECTOR_NOT_FOUND"
INVALID_CONNECTOR_CONFIG = "INVALID_CONNECTOR_CONFIG"
TRANSPORT_ERROR = "TRANSPORT_ERROR"
BIND_ADDRESS_NOT_ALLOWED = "BIND_ADDRESS_NOT_ALLOWED"
TENANT_NOT_REGISTERED = "TENANT_NOT_REGISTERED"
INVALID_SIGNING_INPUT = "INVALID_SIGNING_INPUT"

CONNECTOR_ERROR_HTTP: dict[str, int] = {
    CONNECTOR_DISABLED: 403,
    CONNECTOR_NO_TRANSPORT: 503,
    CONNECTOR_NO_CREDENTIAL: 401,
    AUTH_HEADERS_MISSING: 401,
    INVALID_TIMESTAMP: 401,
    TIMESTAMP_OUT_OF_WINDOW: 401,
    INVALID_NONCE: 401,
    UNKNOWN_CONNECTOR: 401,
    CONNECTOR_REVOKED: 401,
    UNKNOWN_KEY: 401,
    TOKEN_REVOKED: 401,
    TOKEN_EXPIRED: 401,
    SIGNATURE_INVALID: 401,
    NONCE_REPLAYED: 409,
    CROSS_TENANT_DENIED: 403,
    JOB_NOT_FOUND: 404,
    CONNECTOR_INVALID_STATE: 409,
    CONNECTOR_LEASE_OWNER_MISMATCH: 409,
    CONNECTOR_LEASE_EXPIRED: 409,
    CANCEL_REQUESTED_CONFLICT: 409,
    CANCEL_NOT_REQUESTED: 409,
    RESULT_HASH_MISMATCH: 422,
    MISSING_EXECUTION_SOURCE: 422,
    INVALID_REQUEST: 422,
    CONNECTOR_IDEMPOTENCY_CONFLICT: 409,
    NO_JOB_AVAILABLE: 200,
    JOB_CLAIMED: 200,
    HEARTBEAT_OK: 200,
    JOB_COMPLETED: 200,
    JOB_FAILED: 200,
    JOB_CANCELED: 200,
    CONNECTOR_ALREADY_EXISTS: 409,
    CONNECTOR_NOT_FOUND: 404,
    INVALID_CONNECTOR_CONFIG: 422,
    TRANSPORT_ERROR: 503,
    BIND_ADDRESS_NOT_ALLOWED: 403,
    TENANT_NOT_REGISTERED: 404,
    INVALID_SIGNING_INPUT: 422,
}

DEFAULT_CAPABILITIES: tuple[str, ...] = ("echo", "build123d_box")


class ConnectorRuntimeError(CloudContractError):
    """连接器运行时错误（带机器码 + HTTP 状态；消息绝不包含密钥明文）。"""

    def __init__(self, code: str, message: str, http_status: int | None = None):
        super().__init__(code, message)
        self.http_status = int(http_status if http_status is not None else CONNECTOR_ERROR_HTTP.get(code, 400))


def _utc_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json_bytes(value: Any) -> bytes:
    """规范化 JSON 字节（键排序、紧凑、UTF-8、拒绝 NaN/Inf）——签名与结果摘要共用。"""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require_id_value(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise ConnectorRuntimeError(INVALID_REQUEST, f"{field_name} 必须匹配 {ID_PATTERN}")
    return value


def _safe_audit_id(value: Any, fallback: str = "unknown") -> str:
    if isinstance(value, str) and _ID_RE.match(value):
        return value
    return fallback


def _resp(ok: bool, code: str, http_status: int | None = None, message: str = "", **extra: Any) -> dict[str, Any]:
    status = int(http_status if http_status is not None else CONNECTOR_ERROR_HTTP.get(code, 500))
    out: dict[str, Any] = {"ok": bool(ok), "code": code, "http_status": status, "message": message}
    out.update(extra)
    return out


# --------------------------------------------------------------------------- #
# 1) 凭据 / 注册表 / 令牌轮换与吊销
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ConnectorCredential:
    """连接器的一份 HMAC 凭据（进程内内存对象；secret 不进 repr / 审计 / HTTP 状态）。"""

    connector_id: str
    tenant_id: str
    key_id: str
    secret: bytes = field(repr=False)
    created_at: float = 0.0
    expires_at: float | None = None  # 轮换后旧 key 的宽限截止时间（None = 无到期）
    revoked: bool = False
    revoked_at: float | None = None

    def __post_init__(self) -> None:
        _require_id_value(self.connector_id, "connector_id")
        _require_id_value(self.tenant_id, "tenant_id")
        if not isinstance(self.key_id, str) or not re.match(KEY_ID_PATTERN, self.key_id):
            raise ConnectorRuntimeError(INVALID_CONNECTOR_CONFIG, "key_id 必须匹配 key-N 形态")
        if not isinstance(self.secret, (bytes, bytearray)):
            raise ConnectorRuntimeError(INVALID_CONNECTOR_CONFIG, "secret 必须是 bytes（绝不接受 str 明文）")
        if not (MIN_SECRET_BYTES <= len(self.secret) <= MAX_SECRET_BYTES):
            raise ConnectorRuntimeError(
                INVALID_CONNECTOR_CONFIG,
                f"secret 长度必须在 {MIN_SECRET_BYTES}..{MAX_SECRET_BYTES} 字节内",
            )
        if self.revoked and self.revoked_at is None:
            raise ConnectorRuntimeError(INVALID_CONNECTOR_CONFIG, "revoked=True 必须带 revoked_at")

    def is_usable(self, now: float) -> bool:
        if self.revoked:
            return False
        if self.expires_at is not None and now >= self.expires_at:
            return False
        return True

    def public_dict(self) -> dict[str, Any]:
        """对外可见元数据（永不含 secret）。"""
        return {
            "connector_id": self.connector_id,
            "tenant_id": self.tenant_id,
            "key_id": self.key_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "revoked": self.revoked,
            "revoked_at": self.revoked_at,
        }

    def handoff_dict(self) -> dict[str, Any]:
        """回环演示用的凭据交接（含临时 secret hex；生产绝不得走 HTTP 明文下发）。"""
        out = self.public_dict()
        out["secret_hex"] = bytes(self.secret).hex()
        out["ephemeral_loopback_only"] = True
        return out


@dataclass
class _ConnectorAccount:
    connector_id: str
    tenant_id: str
    capabilities: tuple[str, ...]
    keys: dict[str, ConnectorCredential] = field(default_factory=dict)
    current_key_id: str = ""
    revoked: bool = False
    revoked_at: float | None = None
    created_at: float = 0.0


class ConnectorRegistry:
    """云端侧连接器注册表：租户绑定、能力声明、令牌轮换（宽限期）与吊销。"""

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        self._lock = threading.RLock()
        self._accounts: dict[str, _ConnectorAccount] = {}

    def _now(self) -> float:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 or not math.isfinite(value):
            raise ConnectorRuntimeError(INVALID_REQUEST, "clock() 必须返回非负有限 epoch 秒")
        return float(value)

    def _account(self, connector_id: str) -> _ConnectorAccount:
        if not isinstance(connector_id, str) or not _ID_RE.match(connector_id):
            raise ConnectorRuntimeError(INVALID_REQUEST, "connector_id 必须匹配安全标识符")
        account = self._accounts.get(connector_id)
        if account is None:
            raise ConnectorRuntimeError(CONNECTOR_NOT_FOUND, f"连接器 {connector_id!r} 未注册")
        return account

    def register_connector(
        self,
        tenant_id: str,
        connector_id: str,
        *,
        secret: bytes | None = None,
        capabilities: Iterable[str] | None = None,
    ) -> ConnectorCredential:
        tenant_id = _require_id_value(tenant_id, "tenant_id")
        connector_id = _require_id_value(connector_id, "connector_id")
        caps = tuple(sorted(set(capabilities if capabilities is not None else DEFAULT_CAPABILITIES)))
        for cap in caps:
            if not isinstance(cap, str) or not re.match(r"^[a-z][a-z0-9_-]{0,31}$", cap):
                raise ConnectorRuntimeError(INVALID_CONNECTOR_CONFIG, "capability 必须是小写蛇形/连字符短名")
        raw_secret = secrets.token_bytes(32) if secret is None else secret
        if not isinstance(raw_secret, (bytes, bytearray)):
            raise ConnectorRuntimeError(INVALID_CONNECTOR_CONFIG, "secret 必须是 bytes")
        now = self._now()
        with self._lock:
            if connector_id in self._accounts:
                raise ConnectorRuntimeError(CONNECTOR_ALREADY_EXISTS, f"连接器 {connector_id!r} 已注册")
            cred = ConnectorCredential(
                connector_id=connector_id,
                tenant_id=tenant_id,
                key_id="key-1",
                secret=bytes(raw_secret),
                created_at=now,
            )
            account = _ConnectorAccount(
                connector_id=connector_id,
                tenant_id=tenant_id,
                capabilities=caps,
                keys={cred.key_id: cred},
                current_key_id=cred.key_id,
                created_at=now,
            )
            self._accounts[connector_id] = account
            return cred

    def rotate_token(self, connector_id: str, *, grace_s: float = 0.0) -> ConnectorCredential:
        """轮换令牌：旧 key 在 grace_s 秒内仍可验签（0 = 立刻吊销），返回新凭据。"""
        if isinstance(grace_s, bool) or not isinstance(grace_s, (int, float)) or not math.isfinite(grace_s) or grace_s < 0:
            raise ConnectorRuntimeError(INVALID_REQUEST, "grace_s 必须是非负有限秒数")
        now = self._now()
        with self._lock:
            account = self._account(connector_id)
            if account.revoked:
                raise ConnectorRuntimeError(CONNECTOR_REVOKED, f"连接器 {connector_id!r} 已吊销，不能轮换令牌", 409)
            old = account.keys[account.current_key_id]
            if grace_s > 0:
                retired = replace(old, expires_at=now + float(grace_s))
            else:
                retired = replace(old, revoked=True, revoked_at=now, expires_at=now)
            account.keys[retired.key_id] = retired
            next_index = 1
            while f"key-{next_index}" in account.keys:
                next_index += 1
            new_cred = ConnectorCredential(
                connector_id=account.connector_id,
                tenant_id=account.tenant_id,
                key_id=f"key-{next_index}",
                secret=secrets.token_bytes(32),
                created_at=now,
            )
            account.keys[new_cred.key_id] = new_cred
            account.current_key_id = new_cred.key_id
            return new_cred

    def revoke_token(self, connector_id: str, *, key_id: str | None = None) -> ConnectorCredential:
        now = self._now()
        with self._lock:
            account = self._account(connector_id)
            target = key_id or account.current_key_id
            cred = account.keys.get(target)
            if cred is None:
                raise ConnectorRuntimeError(UNKNOWN_KEY, f"连接器 {connector_id!r} 没有 key {target!r}")
            if not cred.revoked:
                cred = replace(cred, revoked=True, revoked_at=now)
                account.keys[target] = cred
            return cred

    def revoke_connector(self, connector_id: str) -> dict[str, Any]:
        now = self._now()
        with self._lock:
            account = self._account(connector_id)
            account.revoked = True
            account.revoked_at = now
            for kid, cred in list(account.keys.items()):
                if not cred.revoked:
                    account.keys[kid] = replace(cred, revoked=True, revoked_at=now)
            return self.describe(connector_id)

    def resolve(self, connector_id: str, key_id: str, now: float | None = None) -> tuple[ConnectorCredential | None, str]:
        """解析凭据：返回 (credential, code)；code 非空表示拒绝原因。"""
        moment = self._now() if now is None else float(now)
        with self._lock:
            account = self._accounts.get(connector_id) if isinstance(connector_id, str) else None
            if account is None:
                return None, UNKNOWN_CONNECTOR
            if account.revoked:
                return None, CONNECTOR_REVOKED
            cred = account.keys.get(key_id) if isinstance(key_id, str) else None
            if cred is None:
                return None, UNKNOWN_KEY
            if cred.revoked:
                return None, TOKEN_REVOKED
            if cred.expires_at is not None and moment >= cred.expires_at:
                return None, TOKEN_EXPIRED
            return cred, ""

    def capabilities(self, connector_id: str) -> tuple[str, ...]:
        with self._lock:
            account = self._accounts.get(connector_id)
            return account.capabilities if account is not None else ()

    def get_credential(self, connector_id: str, key_id: str | None = None) -> ConnectorCredential | None:
        with self._lock:
            account = self._accounts.get(connector_id)
            if account is None:
                return None
            return account.keys.get(key_id or account.current_key_id)

    def describe(self, connector_id: str) -> dict[str, Any]:
        with self._lock:
            account = self._accounts.get(connector_id)
            if account is None:
                raise ConnectorRuntimeError(CONNECTOR_NOT_FOUND, f"连接器 {connector_id!r} 未注册")
            current = account.keys.get(account.current_key_id)
            return {
                "connector_id": account.connector_id,
                "tenant_id": account.tenant_id,
                "capabilities": list(account.capabilities),
                "current_key_id": account.current_key_id,
                "current_key": current.public_dict() if current is not None else None,
                "key_ids": sorted(account.keys),
                "revoked": account.revoked,
                "revoked_at": account.revoked_at,
                "created_at": account.created_at,
            }

    def list_connectors(self, tenant_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            ids = sorted(
                cid for cid, acc in self._accounts.items() if tenant_id is None or acc.tenant_id == tenant_id
            )
        return [self.describe(cid) for cid in ids]

    def __len__(self) -> int:
        with self._lock:
            return len(self._accounts)


# --------------------------------------------------------------------------- #
# 2) HMAC-SHA256 请求签名 / 校验 + nonce 防重放
# --------------------------------------------------------------------------- #
class NonceStore:
    """一次性 nonce 存储（进程内，带回溯窗口 TTL；线程安全）。"""

    def __init__(self, *, ttl_s: float = DEFAULT_NONCE_TTL_SECONDS, max_entries: int = 20000) -> None:
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)) or not math.isfinite(ttl_s) or ttl_s <= 0:
            raise ConnectorRuntimeError(INVALID_REQUEST, "nonce ttl_s 必须为正有限秒数")
        self.ttl_s = float(ttl_s)
        self._max_entries = int(max_entries)
        self._lock = threading.RLock()
        self._seen: dict[tuple[str, str], float] = {}

    def _prune(self, now: float) -> None:
        expired = [k for k, exp in self._seen.items() if exp <= now]
        for key in expired:
            self._seen.pop(key, None)

    def consume(self, connector_id: str, nonce: str, now: float) -> bool:
        """返回 True = 首次使用并记录；False = 窗口内重放。"""
        with self._lock:
            self._prune(now)
            key = (connector_id, nonce)
            existing = self._seen.get(key)
            if existing is not None and existing > now:
                return False
            if len(self._seen) >= self._max_entries and key not in self._seen:
                # 防内存耗尽：先清过期；仍满则淘汰最早到期的条目（fail-safe，不抛错）。
                self._prune(now)
                if len(self._seen) >= self._max_entries:
                    oldest = min(self._seen.items(), key=lambda item: item[1])[0]
                    self._seen.pop(oldest, None)
            self._seen[key] = now + self.ttl_s
            return True

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)


def canonical_request_bytes(
    *,
    method: str,
    path: str,
    connector_id: str,
    tenant_id: str,
    key_id: str,
    timestamp: int,
    nonce: str,
    body: bytes,
) -> bytes:
    """规范化签名串（防路径 / 头注入：任一分量含换行即拒绝）。"""
    if not isinstance(method, str) or not re.match(r"^[A-Z]{3,10}$", method):
        raise ConnectorRuntimeError(INVALID_SIGNING_INPUT, "method 必须是大写 HTTP 方法")
    if not isinstance(path, str) or not path.startswith("/"):
        raise ConnectorRuntimeError(INVALID_SIGNING_INPUT, "path 必须以 / 开头")
    for name, value in (
        ("path", path),
        ("connector_id", connector_id),
        ("tenant_id", tenant_id),
        ("key_id", key_id),
        ("nonce", nonce),
    ):
        if not isinstance(value, str) or not value or any(ch in value for ch in "\r\n\x00"):
            raise ConnectorRuntimeError(INVALID_SIGNING_INPUT, f"{name} 不得为空或含换行/控制字符")
    if isinstance(timestamp, bool) or not isinstance(timestamp, int) or timestamp < 0:
        raise ConnectorRuntimeError(INVALID_SIGNING_INPUT, "timestamp 必须是非负整数 epoch 秒")
    if not isinstance(body, (bytes, bytearray)):
        raise ConnectorRuntimeError(INVALID_SIGNING_INPUT, "body 必须是 bytes")
    lines = [
        method.upper(),
        path,
        connector_id,
        tenant_id,
        key_id,
        str(timestamp),
        nonce,
        _sha256_hex(bytes(body)),
    ]
    return "\n".join(lines).encode("utf-8")


def compute_signature(secret: bytes, canonical: bytes) -> str:
    return hmac.new(bytes(secret), canonical, hashlib.sha256).hexdigest()


def build_signed_headers(
    credential: ConnectorCredential,
    *,
    method: str,
    path: str,
    body: bytes = b"",
    timestamp: int,
    nonce: str,
) -> dict[str, str]:
    if not _NONCE_RE.match(nonce):
        raise ConnectorRuntimeError(INVALID_NONCE, f"nonce 必须匹配 {NONCE_PATTERN}")
    canonical = canonical_request_bytes(
        method=method,
        path=path,
        connector_id=credential.connector_id,
        tenant_id=credential.tenant_id,
        key_id=credential.key_id,
        timestamp=int(timestamp),
        nonce=nonce,
        body=body,
    )
    signature = compute_signature(credential.secret, canonical)
    return {
        HDR_CONNECTOR_ID: credential.connector_id,
        HDR_TENANT_ID: credential.tenant_id,
        HDR_KEY_ID: credential.key_id,
        HDR_TIMESTAMP: str(int(timestamp)),
        HDR_NONCE: nonce,
        HDR_SIGNATURE: signature,
    }


def sign_connector_request(
    credential: ConnectorCredential,
    *,
    method: str,
    path: str,
    body: bytes = b"",
    now: float,
    nonce: str | None = None,
) -> dict[str, str]:
    chosen = nonce if nonce is not None else secrets.token_urlsafe(16)
    return build_signed_headers(
        credential, method=method, path=path, body=body, timestamp=int(now), nonce=chosen
    )


@dataclass(frozen=True)
class AuthResult:
    ok: bool
    code: str
    http_status: int
    message: str = ""
    connector_id: str | None = None
    tenant_id: str | None = None
    key_id: str | None = None
    capabilities: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "http_status": self.http_status,
            "message": self.message,
            "connector_id": self.connector_id,
            "tenant_id": self.tenant_id,
            "key_id": self.key_id,
            "capabilities": list(self.capabilities),
        }


def _auth_fail(code: str, message: str, **partial: Any) -> AuthResult:
    return AuthResult(ok=False, code=code, http_status=CONNECTOR_ERROR_HTTP.get(code, 401), message=message, **partial)


def verify_signed_request(
    *,
    method: str,
    path: str,
    headers: Mapping[str, str] | Any,
    body: bytes,
    registry: ConnectorRegistry,
    nonce_store: NonceStore,
    now: float,
    skew_seconds: float = DEFAULT_SKEW_SECONDS,
) -> AuthResult:
    """校验连接器签名请求（顺序：头齐全 → 凭据 → 租户绑定 → 时间戳 → 签名 → nonce）。"""
    try:
        items = headers.items() if hasattr(headers, "items") else []
        normalized = {str(k).lower(): str(v) for k, v in items}
    except Exception:
        normalized = {}
    missing = [name for name in REQUIRED_HEADERS if not normalized.get(name.lower(), "").strip()]
    if missing:
        return _auth_fail(AUTH_HEADERS_MISSING, f"缺少签名头：{', '.join(missing)}")

    connector_id = normalized[HDR_CONNECTOR_ID.lower()].strip()
    tenant_header = normalized[HDR_TENANT_ID.lower()].strip()
    key_id = normalized[HDR_KEY_ID.lower()].strip()
    ts_raw = normalized[HDR_TIMESTAMP.lower()].strip()
    nonce = normalized[HDR_NONCE.lower()].strip()
    provided_sig = normalized[HDR_SIGNATURE.lower()].strip().lower()
    partial = {"connector_id": connector_id, "tenant_id": tenant_header, "key_id": key_id}

    if not _ID_RE.match(connector_id):
        return _auth_fail(UNKNOWN_CONNECTOR, "connector_id 非法", **partial)
    try:
        if not re.match(r"^[0-9]{1,12}$", ts_raw):
            raise ValueError
        timestamp = int(ts_raw)
    except Exception:
        return _auth_fail(INVALID_TIMESTAMP, "X-AIS-Timestamp 必须是整数 epoch 秒", **partial)
    if not _NONCE_RE.match(nonce):
        return _auth_fail(INVALID_NONCE, f"X-AIS-Nonce 必须匹配 {NONCE_PATTERN}", **partial)

    credential, err_code = registry.resolve(connector_id, key_id, now=now)
    if credential is None:
        messages = {
            UNKNOWN_CONNECTOR: "连接器未注册",
            CONNECTOR_REVOKED: "连接器已吊销",
            UNKNOWN_KEY: "未知 key_id",
            TOKEN_REVOKED: "令牌已吊销",
            TOKEN_EXPIRED: "令牌已过轮换宽限期",
        }
        return _auth_fail(err_code, messages.get(err_code, "连接器凭据不可用"), **partial)

    if tenant_header != credential.tenant_id:
        return _auth_fail(CROSS_TENANT_DENIED, "请求头租户与连接器绑定租户不一致（跨租户访问被拒）", **partial)

    if isinstance(skew_seconds, bool) or not isinstance(skew_seconds, (int, float)) or not math.isfinite(skew_seconds) or skew_seconds < 0:
        raise ConnectorRuntimeError(INVALID_REQUEST, "skew_seconds 必须是非负有限秒数")
    drift = abs(float(now) - float(timestamp))
    if drift > float(skew_seconds):
        return _auth_fail(
            TIMESTAMP_OUT_OF_WINDOW,
            f"时间戳漂移 {drift:.1f}s 超过窗口 ±{float(skew_seconds):.0f}s",
            **partial,
        )

    try:
        canonical = canonical_request_bytes(
            method=method,
            path=path,
            connector_id=connector_id,
            tenant_id=tenant_header,
            key_id=key_id,
            timestamp=timestamp,
            nonce=nonce,
            body=body,
        )
    except CloudContractError as exc:
        return _auth_fail(INVALID_SIGNING_INPUT, exc.message, **partial)
    expected_sig = compute_signature(credential.secret, canonical)
    if not _HEX64_RE.match(provided_sig) or not hmac.compare_digest(expected_sig, provided_sig):
        return _auth_fail(SIGNATURE_INVALID, "HMAC-SHA256 签名校验失败", **partial)

    if not nonce_store.consume(connector_id, nonce, float(now)):
        return _auth_fail(NONCE_REPLAYED, "nonce 在窗口内已使用（重放请求被拒）", **partial)

    return AuthResult(
        ok=True,
        code=CONNECTOR_OK,
        http_status=200,
        message="签名校验通过",
        connector_id=connector_id,
        tenant_id=credential.tenant_id,
        key_id=key_id,
        capabilities=registry.capabilities(connector_id),
    )



# --------------------------------------------------------------------------- #
# 3) 云端调度器 CloudJobDispatcher
# --------------------------------------------------------------------------- #
class CloudJobDispatcher:
    """云端任务调度器端：连接器鉴权 + 任务签发/心跳/完成/失败/取消 + 配额结算 + 审计。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        skew_seconds: float = DEFAULT_SKEW_SECONDS,
        nonce_ttl_s: float | None = None,
        rng_sample: float = 0.5,
    ) -> None:
        if clock is not None and not callable(clock):
            raise ConnectorRuntimeError(INVALID_REQUEST, "clock 必须是可调用对象（返回 epoch 秒）")
        if isinstance(rng_sample, bool) or not isinstance(rng_sample, (int, float)) or not (0.0 <= float(rng_sample) <= 1.0):
            raise ConnectorRuntimeError(INVALID_REQUEST, "rng_sample 必须在 [0, 1] 内")
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        self.skew_seconds = float(skew_seconds)
        self._rng_sample = float(rng_sample)
        self._lock = threading.RLock()
        self.contract = CloudServiceContract(clock=self._clock)
        self.registry = ConnectorRegistry(clock=self._clock)
        self.nonces = NonceStore(ttl_s=float(nonce_ttl_s if nonce_ttl_s is not None else max(self.skew_seconds * 2.0, DEFAULT_NONCE_TTL_SECONDS)))
        self._job_specs: dict[str, dict[str, Any]] = {}
        self._progress: dict[str, dict[str, Any]] = {}
        self._completions: dict[str, dict[str, Any]] = {}
        self._heartbeat_counts: dict[str, int] = {}

    # ------------------------------ 基础访问 ------------------------------ #
    def _now(self) -> float:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ConnectorRuntimeError(INVALID_REQUEST, "clock() 必须返回非负有限 epoch 秒")
        return float(value)

    @property
    def audit_sink(self) -> AuditSink:
        return self.contract.observability.audit_sink

    def _audit(
        self,
        *,
        tenant_id: Any,
        actor_id: Any,
        action: str,
        decision: str,
        reason_code: str,
        resource_type: str,
        resource_id: Any,
        details: Mapping[str, Any] | None = None,
    ) -> Any:
        """写审计（尽力而为；details 绝不包含密钥/明文凭据）。"""
        try:
            tid = _safe_audit_id(tenant_id, "unknown")
            trace = self.contract.observability.start_trace(tenant_id=tid, request_id=None)
            return self.contract.observability.audit(
                trace,
                actor_id=_safe_audit_id(actor_id, "unknown-actor"),
                action=action,
                decision=decision,
                reason_code=reason_code,
                resource_type=resource_type,
                resource_id=_safe_audit_id(resource_id, "unknown-resource"),
                details=details or {},
            )
        except Exception:
            return None

    # ------------------------------ 租户 / 连接器管理 ------------------------------ #
    def register_tenant(self, tenant_id: str, *, plan: Any = None, policy: QueuePolicy | None = None) -> Any:
        return self.contract.register_tenant(tenant_id, plan=plan, policy=policy)

    def tenants(self) -> tuple[str, ...]:
        return self.contract.tenants()

    def register_connector(
        self,
        tenant_id: str,
        connector_id: str,
        *,
        secret: bytes | None = None,
        capabilities: Iterable[str] | None = None,
    ) -> ConnectorCredential:
        if tenant_id not in self.contract.tenants():
            raise ConnectorRuntimeError(TENANT_NOT_REGISTERED, f"租户 {tenant_id!r} 未注册")
        cred = self.registry.register_connector(tenant_id, connector_id, secret=secret, capabilities=capabilities)
        self._audit(
            tenant_id=tenant_id,
            actor_id="system-admin",
            action="connector:register",
            decision="allow",
            reason_code=CONNECTOR_OK,
            resource_type="api_key",
            resource_id=cred.key_id,
            details={"connector_id": connector_id, "capability_count": len(self.registry.capabilities(connector_id))},
        )
        return cred

    def rotate_token(self, connector_id: str, *, grace_s: float = 0.0) -> ConnectorCredential:
        old = self.registry.describe(connector_id)
        cred = self.registry.rotate_token(connector_id, grace_s=grace_s)
        self._audit(
            tenant_id=cred.tenant_id,
            actor_id="system-admin",
            action="connector:rotate_token",
            decision="allow",
            reason_code=CONNECTOR_OK,
            resource_type="api_key",
            resource_id=cred.key_id,
            details={"connector_id": connector_id, "grace_s": float(grace_s), "retired_key_id": old["current_key_id"]},
        )
        return cred

    def revoke_token(self, connector_id: str, *, key_id: str | None = None) -> ConnectorCredential:
        cred = self.registry.revoke_token(connector_id, key_id=key_id)
        self._audit(
            tenant_id=cred.tenant_id,
            actor_id="system-admin",
            action="connector:revoke_token",
            decision="allow",
            reason_code=CONNECTOR_OK,
            resource_type="api_key",
            resource_id=cred.key_id,
            details={"connector_id": connector_id},
        )
        return cred

    def revoke_connector(self, connector_id: str) -> dict[str, Any]:
        info = self.registry.describe(connector_id)
        out = self.registry.revoke_connector(connector_id)
        self._audit(
            tenant_id=info["tenant_id"],
            actor_id="system-admin",
            action="connector:revoke",
            decision="allow",
            reason_code=CONNECTOR_OK,
            resource_type="api_key",
            resource_id=info["current_key_id"],
            details={"connector_id": connector_id},
        )
        return out

    def describe_connector(self, connector_id: str) -> dict[str, Any]:
        return self.registry.describe(connector_id)

    # ------------------------------ 提交任务（用户侧） ------------------------------ #
    def submit_job(
        self,
        principal: Principal,
        *,
        tenant_id: str,
        project_id: str,
        dimension: str,
        amount: float,
        idempotency_key: str,
        params: Mapping[str, Any] | None = None,
        job_id: str | None = None,
        trace: Any = None,
    ) -> ServiceCallResult:
        spec_params = dict(json.loads(json.dumps(params))) if isinstance(params, Mapping) else {}
        res = self.contract.submit_job(
            principal,
            tenant_id=tenant_id,
            project_id=project_id,
            dimension=dimension,
            amount=amount,
            idempotency_key=idempotency_key,
            params=spec_params,
            job_id=job_id,
            trace=trace,
        )
        if res.ok and res.job_id is not None:
            with self._lock:
                self._job_specs.setdefault(
                    res.job_id,
                    {
                        "params": spec_params,
                        "dimension": dimension,
                        "amount": float(amount),
                        "project_id": project_id,
                        "submitted_by": principal.principal_id,
                    },
                )
        return res

    def cancel_job(self, principal: Principal, *, tenant_id: str, job_id: str, reason: str = "", trace: Any = None) -> ServiceCallResult:
        return self.contract.cancel_job(principal, tenant_id=tenant_id, job_id=job_id, reason=reason, trace=trace)

    def reverse_settlement(
        self,
        principal: Principal,
        *,
        tenant_id: str,
        settle_entry_id: str,
        idempotency_key: str,
        reason: str,
        trace: Any = None,
    ) -> ServiceCallResult:
        return self.contract.reverse_settlement(
            principal,
            tenant_id=tenant_id,
            settle_entry_id=settle_entry_id,
            idempotency_key=idempotency_key,
            reason=reason,
            trace=trace,
        )

    # ------------------------------ 鉴权辅助 ------------------------------ #
    def _authenticate(self, method: str, path: str, headers: Mapping[str, str] | Any, body: bytes) -> AuthResult:
        return verify_signed_request(
            method=method,
            path=path,
            headers=headers,
            body=body,
            registry=self.registry,
            nonce_store=self.nonces,
            now=self._now(),
            skew_seconds=self.skew_seconds,
        )

    def _auth_denied(self, auth: AuthResult, *, action: str, resource_type: str = "api_key", resource_id: Any = None) -> dict[str, Any]:
        self._audit(
            tenant_id=auth.tenant_id,
            actor_id=auth.connector_id or "unknown-connector",
            action=action,
            decision="deny",
            reason_code=auth.code,
            resource_type=resource_type,
            resource_id=resource_id or auth.key_id or "unknown-key",
            details={"reason": auth.code},
        )
        return _resp(False, auth.code, auth.http_status, auth.message)

    def _locate_job(self, tenant_id: str, job_id: Any) -> tuple[Any | None, bool]:
        """在绑定租户查任务；不存在时扫描其他租户判断是否跨租户访问。"""
        if not isinstance(job_id, str) or not _ID_RE.match(job_id):
            raise ConnectorRuntimeError(INVALID_REQUEST, "job_id 必须匹配安全标识符")
        own = self.contract.queue(tenant_id).get_job(job_id)
        if own is not None:
            return own, False
        for tid in self.contract.tenants():
            if tid == tenant_id:
                continue
            if self.contract.queue(tid).get_job(job_id) is not None:
                return None, True
        return None, False

    def _job_access_denied(self, auth: AuthResult, job_id: str, *, action: str, code: str, message: str) -> dict[str, Any]:
        self._audit(
            tenant_id=auth.tenant_id,
            actor_id=auth.connector_id,
            action=action,
            decision="deny",
            reason_code=code,
            resource_type="job",
            resource_id=job_id,
            details={"connector_id": auth.connector_id or "unknown"},
        )
        return _resp(False, code, CONNECTOR_ERROR_HTTP.get(code, 403), message, job_id=job_id)

    # ------------------------------ 领单 ------------------------------ #
    def claim_next_job(
        self,
        *,
        headers: Mapping[str, str] | Any,
        method: str,
        path: str,
        body: bytes,
        job_id: str | None = None,
        requested_tenant_id: str | None = None,
    ) -> dict[str, Any]:
        auth = self._authenticate(method, path, headers, body)
        if not auth.ok:
            return self._auth_denied(auth, action="connector:claim")
        if requested_tenant_id is not None and requested_tenant_id != auth.tenant_id:
            self._audit(
                tenant_id=auth.tenant_id,
                actor_id=auth.connector_id,
                action="connector:claim",
                decision="deny",
                reason_code=CROSS_TENANT_DENIED,
                resource_type="job",
                resource_id="cross-tenant",
                details={"requested_tenant_id": str(requested_tenant_id)[:64]},
            )
            return _resp(False, CROSS_TENANT_DENIED, 403, "跨租户领单被拒：连接器只能领取绑定租户的任务")
        tenant_id = auth.tenant_id or ""
        queue = self.contract.queue(tenant_id)
        now = self._now()
        candidates: list[Any] = []
        if job_id is not None:
            try:
                job, cross = self._locate_job(tenant_id, job_id)
            except ConnectorRuntimeError as exc:
                return _resp(False, exc.code, exc.http_status, exc.message)
            if cross:
                return self._job_access_denied(
                    auth, job_id, action="connector:claim", code=CROSS_TENANT_DENIED, message="跨租户领单被拒：任务属于其他租户"
                )
            if job is None:
                return _resp(False, JOB_NOT_FOUND, 404, f"找不到任务 {job_id!r}", job_id=job_id)
            candidates = [job]
        else:
            for job in sorted(queue.jobs(tenant_id), key=lambda item: (item.created_at, item.job_id)):
                if job.status != "queued":
                    continue
                if job.next_attempt_at is not None and now < job.next_attempt_at:
                    continue
                required = self._required_capability(job.job_id)
                if required is not None and required not in auth.capabilities:
                    continue
                candidates.append(job)

        for job in candidates:
            lease = self.contract.lease_job(tenant_id, job.job_id, auth.connector_id or "")
            if not lease.ok:
                if job_id is not None:
                    return _resp(False, lease.code, lease.http_status, lease.message, job_id=job.job_id, service=lease.to_dict())
                continue
            start = self.contract.start_job(tenant_id, job.job_id, auth.connector_id or "")
            if not start.ok:
                return _resp(False, start.code, start.http_status, start.message, job_id=job.job_id, service=start.to_dict())
            claimed = queue.get_job(job.job_id)
            if claimed is None:  # pragma: no cover - 防御性
                return _resp(False, JOB_NOT_FOUND, 404, "任务在领单后消失", job_id=job.job_id)
            spec = self._job_specs.get(job.job_id, {"params": {}, "dimension": None, "amount": None})
            self._audit(
                tenant_id=tenant_id,
                actor_id=auth.connector_id,
                action="connector:claim",
                decision="allow",
                reason_code=JOB_CLAIMED,
                resource_type="job",
                resource_id=job.job_id,
                details={"attempt": claimed.attempts, "lease_ttl_s": queue.policy.lease_ttl_s},
            )
            return _resp(
                True,
                JOB_CLAIMED,
                200,
                f"连接器 {auth.connector_id} 已领取任务 {job.job_id}（第 {claimed.attempts}/{claimed.max_attempts} 次尝试）",
                job={
                    "job_id": claimed.job_id,
                    "tenant_id": claimed.tenant_id,
                    "project_id": claimed.project_id,
                    "status": claimed.status,
                    "attempt": claimed.attempts,
                    "max_attempts": claimed.max_attempts,
                    "lease_owner": claimed.lease_owner,
                    "lease_expires_at": claimed.lease_expires_at,
                    "spec": spec,
                },
                trace_id=start.trace_id,
            )

        return _resp(True, NO_JOB_AVAILABLE, 200, "当前没有可领取的任务", job=None)

    def _required_capability(self, job_id: str) -> str | None:
        spec = self._job_specs.get(job_id)
        if not isinstance(spec, Mapping):
            return None
        params = spec.get("params")
        if not isinstance(params, Mapping):
            return None
        required = params.get("required_capability")
        return required if isinstance(required, str) and required else None

    # ------------------------------ 心跳 / 进度 ------------------------------ #
    def heartbeat(
        self,
        *,
        headers: Mapping[str, str] | Any,
        method: str,
        path: str,
        body: bytes,
        job_id: str,
        progress: Any = None,
    ) -> dict[str, Any]:
        auth = self._authenticate(method, path, headers, body)
        if not auth.ok:
            return self._auth_denied(auth, action="connector:heartbeat")
        tenant_id = auth.tenant_id or ""
        try:
            job, cross = self._locate_job(tenant_id, job_id)
        except ConnectorRuntimeError as exc:
            return _resp(False, exc.code, exc.http_status, exc.message)
        if cross:
            return self._job_access_denied(
                auth, job_id, action="connector:heartbeat", code=CROSS_TENANT_DENIED, message="跨租户心跳被拒"
            )
        if job is None:
            return _resp(False, JOB_NOT_FOUND, 404, f"找不到任务 {job_id!r}", job_id=job_id)
        if job.lease_owner != auth.connector_id:
            if job.status in ("leased", "running"):
                return self._job_access_denied(
                    auth,
                    job_id,
                    action="connector:heartbeat",
                    code=CONNECTOR_LEASE_OWNER_MISMATCH,
                    message="任务租约不属于当前连接器",
                )
            return _resp(False, CONNECTOR_INVALID_STATE, 409, f"任务状态为 {job.status}，无法心跳", job_id=job_id, job_status=job.status)
        if job.status not in ("leased", "running"):
            return _resp(False, CONNECTOR_INVALID_STATE, 409, f"任务状态为 {job.status}，无法心跳", job_id=job_id, job_status=job.status)

        now = self._now()
        if job.lease_expires_at is not None and now >= job.lease_expires_at:
            return _resp(False, CONNECTOR_LEASE_EXPIRED, 409, "租约已过期，需等待调度器回收重新入队", job_id=job_id, job_status=job.status)

        if progress is not None:
            if isinstance(progress, bool) or not isinstance(progress, (int, float)) or not math.isfinite(progress) or not (0.0 <= float(progress) <= 100.0):
                return _resp(False, INVALID_REQUEST, 422, "progress 必须是 0..100 的有限数值", job_id=job_id)

        queue = self.contract.queue(tenant_id)
        new_expiry = now + float(queue.policy.lease_ttl_s)
        with queue._lock:  # noqa: SLF001 - 冻结契约无公开续租方法，仅原地续租 lease_expires_at
            current = queue._jobs.get(job_id)  # noqa: SLF001
            if current is None or current.status not in ("leased", "running") or current.lease_owner != auth.connector_id:
                return _resp(False, CONNECTOR_INVALID_STATE, 409, "任务状态已变化，续租失败", job_id=job_id)
            updated = replace(current, lease_expires_at=new_expiry, updated_at=now)
            queue._jobs[job_id] = updated  # noqa: SLF001

        with self._lock:
            seq = self._heartbeat_counts.get(job_id, 0) + 1
            self._heartbeat_counts[job_id] = seq
            if progress is not None:
                prev_seq = int(self._progress.get(job_id, {}).get("seq", 0)) + 1
                self._progress[job_id] = {"progress": float(progress), "at": now, "seq": prev_seq, "status": updated.status}

        self._audit(
            tenant_id=tenant_id,
            actor_id=auth.connector_id,
            action="connector:heartbeat",
            decision="allow",
            reason_code=HEARTBEAT_OK,
            resource_type="job",
            resource_id=job_id,
            details={"heartbeat_seq": seq, "cancel_requested": str(bool(updated.cancel_requested))},
        )
        return _resp(
            True,
            HEARTBEAT_OK,
            200,
            "心跳已确认并续租",
            job_id=job_id,
            job_status=updated.status,
            cancel_requested=bool(updated.cancel_requested),
            lease_expires_at=new_expiry,
            heartbeat_seq=seq,
            progress=self._progress.get(job_id, {}).get("progress") if progress is not None else None,
        )

    # ------------------------------ 完成 / 结果校验 / 结算 ------------------------------ #
    def complete_job(
        self,
        *,
        headers: Mapping[str, str] | Any,
        method: str,
        path: str,
        body: bytes,
        job_id: str,
        result: Any = None,
        result_sha256: Any = None,
        actual: Any = None,
        execution_source: Any = None,
        reason: str = "",
    ) -> dict[str, Any]:
        auth = self._authenticate(method, path, headers, body)
        if not auth.ok:
            return self._auth_denied(auth, action="connector:complete")
        tenant_id = auth.tenant_id or ""
        try:
            job, cross = self._locate_job(tenant_id, job_id)
        except ConnectorRuntimeError as exc:
            return _resp(False, exc.code, exc.http_status, exc.message)
        if cross:
            return self._job_access_denied(
                auth, job_id, action="connector:complete", code=CROSS_TENANT_DENIED, message="跨租户完成上报被拒"
            )
        if job is None:
            return _resp(False, JOB_NOT_FOUND, 404, f"找不到任务 {job_id!r}", job_id=job_id)

        if result is None:
            result = {}
        try:
            result_bytes = _canonical_json_bytes(result)
        except (TypeError, ValueError) as exc:
            return _resp(False, INVALID_REQUEST, 422, f"result 必须可规范化为 JSON：{exc}", job_id=job_id)
        computed_sha = _sha256_hex(result_bytes)
        if not isinstance(result_sha256, str) or not _HEX64_RE.match(result_sha256.lower()):
            return _resp(False, INVALID_REQUEST, 422, "result_sha256 必须是 64 位十六进制 SHA-256", job_id=job_id)
        declared_sha = result_sha256.lower()

        if job.status == "succeeded":
            stored = self._completions.get(job_id)
            if stored is not None and stored.get("tenant_id") == tenant_id and stored.get("sha256") == computed_sha and declared_sha == computed_sha:
                return _resp(
                    True,
                    JOB_COMPLETED,
                    200,
                    "完成回执幂等重放（结果摘要一致）",
                    job_id=job_id,
                    job_status="succeeded",
                    replayed=True,
                    result_sha256=computed_sha,
                    settle_entry_id=stored.get("settle_entry_id"),
                    execution_source=stored.get("execution_source"),
                )
            return _resp(False, CONNECTOR_IDEMPOTENCY_CONFLICT, 409, "任务已完成，但重放结果摘要与原回执不一致", job_id=job_id)

        if job.lease_owner != auth.connector_id:
            return self._job_access_denied(
                auth, job_id, action="connector:complete", code=CONNECTOR_LEASE_OWNER_MISMATCH, message="任务租约不属于当前连接器"
            )
        if job.status != "running":
            return _resp(False, CONNECTOR_INVALID_STATE, 409, f"任务状态为 {job.status}，只有 running 可完成", job_id=job_id, job_status=job.status)
        if job.cancel_requested:
            return _resp(
                False,
                CANCEL_REQUESTED_CONFLICT,
                409,
                "任务已收到取消请求：必须改为 cancel-confirm，不得完成结算",
                job_id=job_id,
                job_status=job.status,
                cancel_requested=True,
            )

        if not hmac.compare_digest(computed_sha, declared_sha):
            self._audit(
                tenant_id=tenant_id,
                actor_id=auth.connector_id,
                action="connector:complete",
                decision="deny",
                reason_code=RESULT_HASH_MISMATCH,
                resource_type="job",
                resource_id=job_id,
                details={"computed_sha256": computed_sha, "declared_sha256": declared_sha},
            )
            return _resp(
                False,
                RESULT_HASH_MISMATCH,
                422,
                "结果 SHA-256 与声明不一致，拒绝结算（任务保持 running，配额零变化）",
                job_id=job_id,
                computed_sha256=computed_sha,
            )

        if not isinstance(execution_source, str) or not execution_source.strip() or len(execution_source) > 128:
            return _resp(False, MISSING_EXECUTION_SOURCE, 422, "必须声明 execution_source（执行来源）", job_id=job_id)
        execution_source = execution_source.strip()

        if actual is None:
            spec_amount = self._job_specs.get(job_id, {}).get("amount")
            actual_value = float(spec_amount) if isinstance(spec_amount, (int, float)) and not isinstance(spec_amount, bool) else None
        else:
            actual_value = actual
        if actual_value is None or isinstance(actual_value, bool) or not isinstance(actual_value, (int, float)) or not math.isfinite(actual_value) or actual_value < 0:
            return _resp(False, INVALID_REQUEST, 422, "actual 必须是非负有限数值", job_id=job_id)

        res = self.contract.complete_job(
            tenant_id,
            job_id,
            auth.connector_id or "",
            actual=float(actual_value),
            idempotency_key=f"settle-{job_id}",
            reason=reason or "connector_complete",
        )
        if not res.ok:
            self._audit(
                tenant_id=tenant_id,
                actor_id=auth.connector_id,
                action="connector:complete",
                decision="deny",
                reason_code=res.code,
                resource_type="job",
                resource_id=job_id,
                details={"service_reason": res.reason_code},
            )
            return _resp(
                False,
                res.code,
                res.http_status,
                res.message,
                job_id=job_id,
                job_status=res.job_status,
                reason_code=res.reason_code,
                service=res.to_dict(),
            )

        with self._lock:
            self._completions[job_id] = {
                "tenant_id": tenant_id,
                "sha256": computed_sha,
                "size": len(result_bytes),
                "execution_source": execution_source,
                "settle_entry_id": res.settle_entry_id,
                "result": result,
                "actual": float(actual_value),
            }
        self._audit(
            tenant_id=tenant_id,
            actor_id=auth.connector_id,
            action="connector:complete",
            decision="allow",
            reason_code=JOB_COMPLETED,
            resource_type="job",
            resource_id=job_id,
            details={
                "result_sha256": computed_sha,
                "result_size": len(result_bytes),
                "execution_source": execution_source,
                "settle_entry_id": res.settle_entry_id or "none",
            },
        )
        return _resp(
            True,
            JOB_COMPLETED,
            200,
            res.message,
            job_id=job_id,
            job_status="succeeded",
            replayed=False,
            result_sha256=computed_sha,
            result_size=len(result_bytes),
            execution_source=execution_source,
            settle_entry_id=res.settle_entry_id,
            service_code=res.code,
            trace_id=res.trace_id,
            service=res.to_dict(),
        )

    # ------------------------------ 失败上报 ------------------------------ #
    def fail_job(
        self,
        *,
        headers: Mapping[str, str] | Any,
        method: str,
        path: str,
        body: bytes,
        job_id: str,
        error_code: Any,
        last_error: str = "",
    ) -> dict[str, Any]:
        auth = self._authenticate(method, path, headers, body)
        if not auth.ok:
            return self._auth_denied(auth, action="connector:fail")
        tenant_id = auth.tenant_id or ""
        try:
            job, cross = self._locate_job(tenant_id, job_id)
        except ConnectorRuntimeError as exc:
            return _resp(False, exc.code, exc.http_status, exc.message)
        if cross:
            return self._job_access_denied(
                auth, job_id, action="connector:fail", code=CROSS_TENANT_DENIED, message="跨租户失败上报被拒"
            )
        if job is None:
            return _resp(False, JOB_NOT_FOUND, 404, f"找不到任务 {job_id!r}", job_id=job_id)
        if job.lease_owner != auth.connector_id:
            return self._job_access_denied(
                auth, job_id, action="connector:fail", code=CONNECTOR_LEASE_OWNER_MISMATCH, message="任务租约不属于当前连接器"
            )
        if job.status not in ("leased", "running"):
            return _resp(False, CONNECTOR_INVALID_STATE, 409, f"任务状态为 {job.status}，无法上报失败", job_id=job_id)

        try:
            res = self.contract.fail_job(
                tenant_id,
                job_id,
                auth.connector_id or "",
                error_code if isinstance(error_code, str) else "",
                str(last_error or "")[:2000],
                rng_sample=self._rng_sample,
            )
        except CloudContractError as exc:
            return _resp(False, exc.code, 422, exc.message, job_id=job_id)
        if not res.ok:
            return _resp(False, res.code, res.http_status, res.message, job_id=job_id, reason_code=res.reason_code, service=res.to_dict())
        queue_code = res.queue_code or res.reason_code
        code = queue_code if queue_code else JOB_FAILED
        # CANCELED 是合作式取消确认（fail 时发现已请求取消 → 直接 canceled + 释放）
        if code == "CANCELED":
            code = JOB_CANCELED
        self._audit(
            tenant_id=tenant_id,
            actor_id=auth.connector_id,
            action="connector:fail",
            decision="allow",
            reason_code=queue_code or JOB_FAILED,
            resource_type="job",
            resource_id=job_id,
            details={
                "error_code": str(error_code)[:64],
                "queue_code": queue_code or "UNKNOWN",
                "retry_delay_s": res.retry_delay_s if res.retry_delay_s is not None else "none",
            },
        )
        return _resp(
            True,
            code,
            200,
            res.message,
            job_id=job_id,
            job_status=res.job_status,
            queue_code=queue_code,
            retry_delay_s=res.retry_delay_s,
            dlq_id=res.dlq_id,
            release_entry_id=res.release_entry_id,
            cancel_outcome=res.cancel_outcome,
            service_code=res.code,
            trace_id=res.trace_id,
            service=res.to_dict(),
        )

    # ------------------------------ 合作式取消确认 ------------------------------ #
    def confirm_cancel(
        self,
        *,
        headers: Mapping[str, str] | Any,
        method: str,
        path: str,
        body: bytes,
        job_id: str,
        reason: str = "",
    ) -> dict[str, Any]:
        auth = self._authenticate(method, path, headers, body)
        if not auth.ok:
            return self._auth_denied(auth, action="connector:cancel_confirm")
        tenant_id = auth.tenant_id or ""
        try:
            job, cross = self._locate_job(tenant_id, job_id)
        except ConnectorRuntimeError as exc:
            return _resp(False, exc.code, exc.http_status, exc.message)
        if cross:
            return self._job_access_denied(
                auth, job_id, action="connector:cancel_confirm", code=CROSS_TENANT_DENIED, message="跨租户取消确认被拒"
            )
        if job is None:
            return _resp(False, JOB_NOT_FOUND, 404, f"找不到任务 {job_id!r}", job_id=job_id)
        if job.status == "canceled" and job.lease_owner is None:
            return _resp(
                True,
                JOB_CANCELED,
                200,
                "任务已取消（幂等重放）",
                job_id=job_id,
                job_status="canceled",
                replayed=True,
                cancel_outcome="canceled",
                release_entry_id=(self._completions.get(job_id) or {}).get("release_entry_id"),
            )
        if job.lease_owner != auth.connector_id:
            return self._job_access_denied(
                auth, job_id, action="connector:cancel_confirm", code=CONNECTOR_LEASE_OWNER_MISMATCH, message="任务租约不属于当前连接器"
            )
        if job.status not in ("leased", "running"):
            return _resp(False, CONNECTOR_INVALID_STATE, 409, f"任务状态为 {job.status}，无法确认取消", job_id=job_id)
        if not job.cancel_requested:
            return _resp(False, CANCEL_NOT_REQUESTED, 409, "任务并未请求取消", job_id=job_id)

        res = self.contract.confirm_cancel_job(tenant_id, job_id, auth.connector_id or "", reason=reason or "connector_abort")
        if not res.ok:
            return _resp(False, res.code, res.http_status, res.message, job_id=job_id, reason_code=res.reason_code, service=res.to_dict())
        with self._lock:
            self._completions.setdefault(job_id, {})
            self._completions[job_id].update({"release_entry_id": res.release_entry_id, "canceled": True})
        self._audit(
            tenant_id=tenant_id,
            actor_id=auth.connector_id,
            action="connector:cancel_confirm",
            decision="allow",
            reason_code=JOB_CANCELED,
            resource_type="job",
            resource_id=job_id,
            details={"release_entry_id": res.release_entry_id or "none", "cancel_outcome": res.cancel_outcome or "canceled"},
        )
        return _resp(
            True,
            JOB_CANCELED,
            200,
            res.message,
            job_id=job_id,
            job_status="canceled",
            replayed=False,
            cancel_outcome=res.cancel_outcome or "canceled",
            release_entry_id=res.release_entry_id,
            service_code=res.code,
            trace_id=res.trace_id,
            service=res.to_dict(),
        )

    # ------------------------------ 租约回收 ------------------------------ #
    def reap_expired_leases(self) -> list[dict[str, Any]]:
        reaped: list[dict[str, Any]] = []
        for tenant_id in self.contract.tenants():
            queue = self.contract.queue(tenant_id)
            for result in queue.reap_expired_leases():
                job = result.job
                item = {
                    "tenant_id": tenant_id,
                    "ok": result.ok,
                    "code": result.code,
                    "http_status": result.http_status,
                    "message": result.message,
                    "job_id": job.job_id if job is not None else None,
                    "job_status": job.status if job is not None else None,
                    "attempts": job.attempts if job is not None else None,
                    "retry_delay_s": result.retry_delay_s,
                    "dlq_id": result.dead_letter.dlq_id if result.dead_letter is not None else None,
                    "release_entry_id": (
                        result.release_result.entry.entry_id
                        if result.release_result is not None and result.release_result.entry is not None
                        else None
                    ),
                }
                reaped.append(item)
                self._audit(
                    tenant_id=tenant_id,
                    actor_id="system-reaper",
                    action="connector:reap_lease",
                    decision="allow",
                    reason_code=result.code,
                    resource_type="job",
                    resource_id=job.job_id if job is not None else "unknown-job",
                    details={
                        "job_status": item["job_status"] or "unknown",
                        "attempts": item["attempts"] if item["attempts"] is not None else 0,
                        "retry_delay_s": item["retry_delay_s"] if item["retry_delay_s"] is not None else "none",
                    },
                )
        return reaped

    # ------------------------------ 查询 / 校验 / 状态 ------------------------------ #
    def get_job(self, tenant_id: str, job_id: str) -> dict[str, Any] | None:
        if tenant_id not in self.contract.tenants():
            return None
        job = self.contract.queue(tenant_id).get_job(job_id)
        if job is None:
            return None
        spec = self._job_specs.get(job_id, {})
        completion = self._completions.get(job_id, {})
        return {
            "job": job.to_dict(),
            "spec": spec,
            "progress": self._progress.get(job_id),
            "heartbeat_count": self._heartbeat_counts.get(job_id, 0),
            "completion": {
                "sha256": completion.get("sha256"),
                "size": completion.get("size"),
                "execution_source": completion.get("execution_source"),
                "settle_entry_id": completion.get("settle_entry_id"),
                "release_entry_id": completion.get("release_entry_id"),
                "actual": completion.get("actual"),
            }
            if completion
            else None,
        }

    def verify_audit_chain(self) -> tuple[str, ...]:
        """审计哈希链校验（等价 ``AuditSink.verify``；空元组 = 链完整）。"""
        return self.audit_sink.verify_invariants()

    def verify(self) -> tuple[str, ...]:
        """全链路校验：账本不变量 + 队列/预占一致性 + 审计哈希链（空元组 = 全部成立）。"""
        violations: list[str] = list(self.contract.verify_invariants())
        for violation in self.verify_audit_chain():
            if f"AUDIT:{violation}" not in violations:
                violations.append(f"AUDIT:{violation}")
        with self._lock:
            for job_id, completion in self._completions.items():
                if completion.get("sha256") is None and not completion.get("canceled") and completion.get("release_entry_id") is None:
                    violations.append(f"COMPLETION_WITHOUT_PAYLOAD:{job_id}")
        return tuple(violations)

    verify_invariants = verify

    def audit_events(self, *, tenant_id: str | None = None, action: str | None = None, decision: str | None = None) -> list[dict[str, Any]]:
        events = self.audit_sink.entries(tenant_id=tenant_id, action=action, decision=decision)
        return [event.to_dict() for event in events]

    def ledger_summary(self, tenant_id: str) -> dict[str, Any]:
        return self.contract.ledger(tenant_id).summary()

    def queue_policy(self, tenant_id: str) -> QueuePolicy:
        return self.contract.queue(tenant_id).policy

    def status(self) -> dict[str, Any]:
        return {
            "runtime_version": CONNECTOR_RUNTIME_VERSION,
            "wire_version": CONNECTOR_WIRE_VERSION,
            "loopback_only": True,
            "real_cloud_connected": False,
            "real_cad_connected": False,
            "default_connector_enabled": False,
            "tenants": list(self.contract.tenants()),
            "connector_count": len(self.registry),
            "audit_event_count": self.audit_sink.count(),
            "nonce_store_entries": len(self.nonces),
            "utc_now": _utc_iso(self._now()),
        }


# --------------------------------------------------------------------------- #
# 4) 连接器端 LocalConnectorRuntime + 执行器
# --------------------------------------------------------------------------- #
class ConnectorJobCanceled(Exception):
    """执行器收到云端 cancel_requested 中止信号（由 ExecutionContext.checkpoint 抛出）。"""


class ConnectorExecutionError(Exception):
    """执行器显式失败（带机器错误码；可重试错误走退避，POISON_MESSAGE 等不可重试直接 DLQ）。"""

    def __init__(self, error_code: str = "EXECUTION_FAILED", message: str = ""):
        super().__init__(f"[{error_code}] {message}")
        self.error_code = error_code
        self.message = message


@dataclass
class ConnectorRunResult:
    outcome: str  # disabled | idle | completed | failed | canceled | error
    code: str
    http_status: int
    message: str = ""
    job_id: str | None = None
    execution_source: str | None = None
    result_sha256: str | None = None
    settle_entry_id: str | None = None
    release_entry_id: str | None = None
    cancel_outcome: str | None = None
    retry_delay_s: float | None = None
    dlq_id: str | None = None
    replayed: bool = False
    service_code: str | None = None
    steps: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "outcome": self.outcome,
            "code": self.code,
            "http_status": self.http_status,
            "message": self.message,
        }
        for name in (
            "job_id",
            "execution_source",
            "result_sha256",
            "settle_entry_id",
            "release_entry_id",
            "cancel_outcome",
            "retry_delay_s",
            "dlq_id",
            "replayed",
            "service_code",
        ):
            value = getattr(self, name)
            if value is not None and value is not False:
                out[name] = value
        out["steps"] = list(self.steps)
        return out


def path_for(template: str, job_id: str) -> str:
    return template.format(job_id=job_id)


class ExecutionContext:
    """传给执行器的上下文：进度上报 / 心跳 / 取消检查点。"""

    def __init__(self, connector: "LocalConnectorRuntime", job: Mapping[str, Any]) -> None:
        self._connector = connector
        self.job = dict(job)
        self.job_id = str(job.get("job_id", ""))
        self.steps: list[str] = []
        self.execution_source: str = connector.execution_source
        self.last_heartbeat: dict[str, Any] = {}

    def checkpoint(self, label: str | None = None, progress: float | None = None) -> dict[str, Any]:
        """发送心跳（可带 progress）；收到 cancel_requested 立即抛 ConnectorJobCanceled。"""
        if label:
            self.steps.append(label)
        status, data = self._connector.heartbeat(self.job_id, progress=progress)
        if status != 200 or not data.get("ok"):
            raise ConnectorExecutionError(
                str(data.get("code", "HEARTBEAT_FAILED")),
                str(data.get("message", f"heartbeat failed with HTTP {status}")),
            )
        self.last_heartbeat = data
        if data.get("cancel_requested"):
            raise ConnectorJobCanceled(f"云端下发取消信号：job {self.job_id}")
        return data

    def report_progress(self, progress: float, label: str | None = None) -> dict[str, Any]:
        return self.checkpoint(label=label, progress=progress)

    def heartbeat(self) -> dict[str, Any]:
        return self.checkpoint()


class InjectedTaskExecutor:
    """注入的确定性任务执行器（诚实标注 execution_source="injected_task"，不是 CAD 建模）。"""

    execution_source = "injected_task"

    def __init__(self, function: Callable[[dict[str, Any], ExecutionContext], Any]) -> None:
        if not callable(function):
            raise ConnectorRuntimeError(INVALID_REQUEST, "InjectedTaskExecutor 需要可调用 function")
        self._function = function

    def __call__(self, spec: dict[str, Any], ctx: ExecutionContext) -> Any:
        return self._function(spec, ctx)


def _spec_task_payload(spec: Any) -> dict[str, Any]:
    if not isinstance(spec, Mapping):
        return {}
    params = spec.get("params")
    if isinstance(params, Mapping):
        task = params.get("task")
        if isinstance(task, Mapping):
            return dict(task)
        return dict(params)
    task = spec.get("task")
    if isinstance(task, Mapping):
        return dict(task)
    return dict(spec)


def deterministic_echo_task(spec: dict[str, Any], ctx: ExecutionContext) -> dict[str, Any]:
    """确定性注入任务：校验输入 → 心跳(25%) → 摘要 → 进度(75%) → 返回可复算结果。"""
    ctx.checkpoint(label="validate", progress=25.0)
    payload = _spec_task_payload(spec)
    digest = _sha256_hex(_canonical_json_bytes(payload))
    ctx.report_progress(75.0, label="digest")
    return {
        "task": "echo",
        "echo": payload,
        "input_sha256": digest,
        "computed_by": "deterministic_echo_task",
        "worker": ctx.job_id,
    }


class LocalConnectorRuntime:
    """本地连接器端（默认禁用；零真实云 / 零真实 CAD；只经注入回环传输签名收发）。"""

    def __init__(
        self,
        *,
        connector_id: str,
        tenant_id: str,
        credential: ConnectorCredential | None = None,
        transport: Callable[[str, str, dict[str, str], bytes], tuple[int, dict[str, Any]]] | None = None,
        executor: Callable[[dict[str, Any], ExecutionContext], Any] | None = None,
        capabilities: Iterable[str] | None = None,
        clock: Callable[[], float] | None = None,
        enabled: bool = False,
        default_actual: float = 1.0,
    ) -> None:
        self.connector_id = _require_id_value(connector_id, "connector_id")
        self.tenant_id = _require_id_value(tenant_id, "tenant_id")
        if credential is not None and (credential.connector_id != connector_id or credential.tenant_id != tenant_id):
            raise ConnectorRuntimeError(INVALID_CONNECTOR_CONFIG, "credential 的 connector_id / tenant_id 与运行时不一致")
        if transport is not None and not callable(transport):
            raise ConnectorRuntimeError(INVALID_CONNECTOR_CONFIG, "transport 必须是可调用对象或 None")
        if executor is not None and not callable(executor):
            raise ConnectorRuntimeError(INVALID_CONNECTOR_CONFIG, "executor 必须是可调用对象或 None")
        if isinstance(default_actual, bool) or not isinstance(default_actual, (int, float)) or not math.isfinite(default_actual) or default_actual < 0:
            raise ConnectorRuntimeError(INVALID_REQUEST, "default_actual 必须是非负有限数值")
        self._credential: ConnectorCredential | None = credential
        self._transport = transport
        self._executor = executor
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        self.enabled = bool(enabled)
        self.default_actual = float(default_actual)
        self.capabilities: tuple[str, ...] = tuple(sorted(set(capabilities if capabilities is not None else DEFAULT_CAPABILITIES)))
        self.requests_sent = 0

    # 诚实状态：永远不宣称连上了真实云或真实 CAD
    @property
    def real_cloud_connected(self) -> bool:
        return False

    @property
    def real_cad_connected(self) -> bool:
        return False

    @property
    def execution_source(self) -> str:
        return str(getattr(self._executor, "execution_source", "injected_task")) if self._executor is not None else "unconfigured"

    def status(self) -> dict[str, Any]:
        cred = self._credential
        return {
            "runtime_version": CONNECTOR_RUNTIME_VERSION,
            "wire_version": CONNECTOR_WIRE_VERSION,
            "connector_id": self.connector_id,
            "tenant_id": self.tenant_id,
            "enabled": self.enabled,
            "real_cloud_connected": False,
            "real_cad_connected": False,
            "loopback_only": True,
            "loopback_transport_configured": self._transport is not None,
            "executor_configured": self._executor is not None,
            "execution_source": self.execution_source,
            "credential_loaded": cred is not None,
            "key_id": cred.key_id if cred is not None else None,
            "capabilities": list(self.capabilities),
            "requests_sent": self.requests_sent,
            "utc_now": _utc_iso(self._now()),
        }

    def _now(self) -> float:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ConnectorRuntimeError(INVALID_REQUEST, "clock() 必须返回非负有限 epoch 秒")
        return float(value)

    def enable(self) -> None:
        self.enabled = True

    def disable(self) -> None:
        self.enabled = False

    def attach_transport(self, transport: Callable[[str, str, dict[str, str], bytes], tuple[int, dict[str, Any]]]) -> None:
        if not callable(transport):
            raise ConnectorRuntimeError(INVALID_CONNECTOR_CONFIG, "transport 必须是可调用对象")
        self._transport = transport

    def set_executor(self, executor: Callable[[dict[str, Any], ExecutionContext], Any]) -> None:
        if not callable(executor):
            raise ConnectorRuntimeError(INVALID_CONNECTOR_CONFIG, "executor 必须是可调用对象")
        self._executor = executor

    def update_credential(self, credential: ConnectorCredential) -> None:
        """轮换后注入新凭据（带外交接；不经过 HTTP）。"""
        if credential.connector_id != self.connector_id or credential.tenant_id != self.tenant_id:
            raise ConnectorRuntimeError(INVALID_CONNECTOR_CONFIG, "新凭据与连接器身份不一致")
        self._credential = credential

    def _request(self, method: str, path: str, payload: Mapping[str, Any] | None) -> tuple[int, dict[str, Any]]:
        if not self.enabled:
            return 403, _resp(False, CONNECTOR_DISABLED, 403, "本地连接器默认禁用（enabled=false）；拒绝收发任何请求")
        cred = self._credential
        if cred is None:
            return 401, _resp(False, CONNECTOR_NO_CREDENTIAL, 401, "连接器未加载凭据")
        if self._transport is None:
            return 503, _resp(False, CONNECTOR_NO_TRANSPORT, 503, "未配置回环传输（transport=None），不发起连接")
        body = _canonical_json_bytes(dict(payload)) if payload is not None else b""
        headers = sign_connector_request(cred, method=method, path=path, body=body, now=self._now())
        self.requests_sent += 1
        try:
            status, data = self._transport(method, path, headers, body)
        except Exception as exc:  # 传输异常诚实上报，不伪造成功
            return 503, _resp(False, TRANSPORT_ERROR, 503, f"回环传输失败：{type(exc).__name__}")
        if not isinstance(data, Mapping):
            return int(status), _resp(False, TRANSPORT_ERROR, int(status), "回环响应不是 JSON 对象")
        out = dict(data)
        if "http_status" not in out:
            out["http_status"] = int(status)
        return int(status), out

    def heartbeat(self, job_id: str, *, progress: float | None = None) -> tuple[int, dict[str, Any]]:
        payload: dict[str, Any] = {}
        if progress is not None:
            payload["progress"] = progress
        return self._request("POST", path_for(PATH_JOB_HEARTBEAT, job_id), payload)

    def report_progress(self, job_id: str, progress: float) -> tuple[int, dict[str, Any]]:
        return self._request("POST", path_for(PATH_JOB_PROGRESS, job_id), {"progress": progress})

    def confirm_cancel(self, job_id: str, reason: str = "connector_abort") -> tuple[int, dict[str, Any]]:
        return self._request("POST", path_for(PATH_JOB_CANCEL_CONFIRM, job_id), {"reason": reason})

    def fail(self, job_id: str, error_code: str, last_error: str = "") -> tuple[int, dict[str, Any]]:
        return self._request("POST", path_for(PATH_JOB_FAIL, job_id), {"error_code": error_code, "last_error": last_error})

    def run_once(self, *, job_id: str | None = None, actual: float | None = None) -> ConnectorRunResult:
        """领单 → 执行 → 上报 → 结算（单次）。默认禁用时零请求直接返回 disabled。"""
        steps: list[str] = []
        if not self.enabled:
            return ConnectorRunResult(
                outcome="disabled",
                code=CONNECTOR_DISABLED,
                http_status=403,
                message="本地连接器默认禁用（enabled=false）；未向任何云端或回环端点发送请求",
            )
        claim_status, claim = self._request("POST", PATH_CLAIM, {"job_id": job_id} if job_id else {})
        steps.append("claim_requested")
        if claim_status != 200 or not claim.get("ok"):
            return ConnectorRunResult(
                outcome="error",
                code=str(claim.get("code", "CLAIM_FAILED")),
                http_status=claim_status,
                message=str(claim.get("message", "")),
                steps=tuple(steps),
            )
        job = claim.get("job")
        if not job:
            return ConnectorRunResult(
                outcome="idle",
                code=NO_JOB_AVAILABLE,
                http_status=200,
                message="当前没有可领取的任务",
                steps=tuple(steps),
            )
        job_id = str(job["job_id"])
        steps.append("claimed")
        ctx = ExecutionContext(self, job)
        ctx.steps.extend(steps)
        steps = ctx.steps

        try:
            ctx.checkpoint(label="started", progress=0.0)
        except ConnectorJobCanceled:
            status, data = self.confirm_cancel(job_id, reason="canceled_before_execution")
            steps.append("cancel_confirmed")
            return self._cancel_result(job_id, status, data, steps)
        except ConnectorExecutionError as exc:
            status, data = self.fail(job_id, exc.error_code, exc.message)
            steps.append("fail_reported")
            return self._fail_result(job_id, status, data, exc.message, steps)

        if self._executor is None:
            status, data = self.fail(job_id, "EXECUTION_FAILED", "executor_not_configured")
            steps.append("fail_reported")
            return self._fail_result(job_id, status, data, "未配置执行器（executor=None）", steps)

        try:
            result = self._executor(job.get("spec", {}) if isinstance(job, Mapping) else {}, ctx)
        except ConnectorJobCanceled:
            status, data = self.confirm_cancel(job_id, reason="connector_aborted_after_cancel_signal")
            steps.append("cancel_confirmed")
            return self._cancel_result(job_id, status, data, steps)
        except ConnectorExecutionError as exc:
            status, data = self.fail(job_id, exc.error_code, exc.message)
            steps.append("fail_reported")
            return self._fail_result(job_id, status, data, exc.message, steps)
        except Exception as exc:  # 未知执行异常：诚实按可重试执行失败上报
            status, data = self.fail(job_id, "EXECUTION_FAILED", f"{type(exc).__name__}: {exc}"[:1900])
            steps.append("fail_reported")
            return self._fail_result(job_id, status, data, f"{type(exc).__name__}: {exc}", steps)

        steps.append("executed")
        try:
            result_bytes = _canonical_json_bytes(result)
        except (TypeError, ValueError) as exc:
            status, data = self.fail(job_id, "RESULT_NOT_SERIALIZABLE", f"result 无法规范化：{exc}"[:1900])
            steps.append("fail_reported")
            return self._fail_result(job_id, status, data, "result 无法规范化为 JSON", steps)
        result_sha = _sha256_hex(result_bytes)
        actual_value = self.default_actual if actual is None else float(actual)
        complete_status, complete = self._request(
            "POST",
            path_for(PATH_JOB_COMPLETE, job_id),
            {
                "result": result,
                "result_sha256": result_sha,
                "actual": actual_value,
                "execution_source": ctx.execution_source,
            },
        )
        steps.append("complete_reported")
        if complete_status == 200 and complete.get("ok"):
            return ConnectorRunResult(
                outcome="completed",
                code=JOB_COMPLETED,
                http_status=200,
                message=str(complete.get("message", "")),
                job_id=job_id,
                execution_source=str(complete.get("execution_source", ctx.execution_source)),
                result_sha256=str(complete.get("result_sha256", result_sha)),
                settle_entry_id=complete.get("settle_entry_id"),
                replayed=bool(complete.get("replayed", False)),
                service_code=complete.get("service_code"),
                steps=tuple(steps),
            )
        return ConnectorRunResult(
            outcome="error",
            code=str(complete.get("code", "COMPLETE_FAILED")),
            http_status=complete_status,
            message=str(complete.get("message", "")),
            job_id=job_id,
            execution_source=ctx.execution_source,
            result_sha256=result_sha,
            steps=tuple(steps),
        )

    def _cancel_result(
        self, job_id: str, status: int, data: Mapping[str, Any], steps: list[str], ctx_steps: list[str] | tuple[str, ...] = ()
    ) -> ConnectorRunResult:
        ok = status == 200 and bool(data.get("ok"))
        return ConnectorRunResult(
            outcome="canceled" if ok else "error",
            code=str(data.get("code", JOB_CANCELED if ok else "CANCEL_CONFIRM_FAILED")),
            http_status=status,
            message=str(data.get("message", "")),
            job_id=job_id,
            release_entry_id=data.get("release_entry_id"),
            cancel_outcome=data.get("cancel_outcome"),
            replayed=bool(data.get("replayed", False)),
            service_code=data.get("service_code"),
            steps=tuple(steps + list(ctx_steps)),
        )

    def _fail_result(
        self,
        job_id: str,
        status: int,
        data: Mapping[str, Any],
        message: str,
        steps: list[str],
        ctx_steps: list[str] | tuple[str, ...] = (),
    ) -> ConnectorRunResult:
        ok = status == 200 and bool(data.get("ok"))
        return ConnectorRunResult(
            outcome="failed" if ok else "error",
            code=str(data.get("code", "FAIL_REPORT_FAILED")),
            http_status=status,
            message=message or str(data.get("message", "")),
            job_id=job_id,
            retry_delay_s=data.get("retry_delay_s"),
            dlq_id=data.get("dlq_id"),
            release_entry_id=data.get("release_entry_id"),
            cancel_outcome=data.get("cancel_outcome"),
            service_code=data.get("service_code"),
            steps=tuple(steps + list(ctx_steps)),
        )

    def drain(self, *, max_jobs: int = 10, actual: float | None = None) -> list[ConnectorRunResult]:
        """连续领取并处理直到空闲（最多 max_jobs 个，防死循环）。"""
        results: list[ConnectorRunResult] = []
        for _ in range(max(0, int(max_jobs))):
            result = self.run_once(actual=actual)
            results.append(result)
            if result.outcome in ("idle", "disabled", "error"):
                break
        return results


__all__ = [
    "API_PREFIX",
    "AUTH_HEADERS_MISSING",
    "AuthResult",
    "BIND_ADDRESS_NOT_ALLOWED",
    "CANCEL_NOT_REQUESTED",
    "CANCEL_REQUESTED_CONFLICT",
    "CONNECTOR_DISABLED",
    "CONNECTOR_ERROR_HTTP",
    "CONNECTOR_RUNTIME_VERSION",
    "CONNECTOR_WIRE_VERSION",
    "CONNECTOR_OK",
    "CloudJobDispatcher",
    "ConnectorCredential",
    "ConnectorExecutionError",
    "ConnectorJobCanceled",
    "ConnectorRegistry",
    "ConnectorRunResult",
    "ConnectorRuntimeError",
    "CROSS_TENANT_DENIED",
    "DEFAULT_CAPABILITIES",
    "DEFAULT_SKEW_SECONDS",
    "ExecutionContext",
    "HDR_CONNECTOR_ID",
    "HDR_KEY_ID",
    "HDR_NONCE",
    "HDR_SIGNATURE",
    "HDR_TENANT_ID",
    "HDR_TIMESTAMP",
    "HEARTBEAT_OK",
    "InjectedTaskExecutor",
    "JOB_CLAIMED",
    "JOB_COMPLETED",
    "JOB_CANCELED",
    "JOB_FAILED",
    "LocalConnectorRuntime",
    "LOOPBACK_HOST",
    "NO_JOB_AVAILABLE",
    "NONCE_REPLAYED",
    "NonceStore",
    "PATH_CLAIM",
    "PATH_JOB_CANCEL_CONFIRM",
    "PATH_JOB_COMPLETE",
    "PATH_JOB_FAIL",
    "PATH_JOB_HEARTBEAT",
    "PATH_JOB_PROGRESS",
    "RESULT_HASH_MISMATCH",
    "SIGNATURE_ALGORITHM",
    "SIGNATURE_INVALID",
    "TIMESTAMP_OUT_OF_WINDOW",
    "TOKEN_EXPIRED",
    "TOKEN_REVOKED",
    "UNKNOWN_CONNECTOR",
    "UNKNOWN_KEY",
    "build_signed_headers",
    "canonical_request_bytes",
    "compute_signature",
    "deterministic_echo_task",
    "path_for",
    "sign_connector_request",
    "verify_signed_request",
]