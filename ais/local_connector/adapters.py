"""E3 本地连接器：统一适配器契约 ``LocalSoftwareAdapter``（8 款软件同一接口）。

契约方法（全部返回统一信封，不抛未捕获异常）：

  * ``probe()`` —— 只读探测本机安装/版本/状态；
  * ``execute_script()`` —— 执行建模脚本（build123d 真沙箱执行；其余软件诚实不可用）；
  * ``open_model()`` —— 打开并校验模型（魔数 + 包围盒 + 体积）；
  * ``save_model()`` —— 校验后原子保存；
  * ``export_model()`` —— 真实格式转换并回读校验。

诚实边界：

  * **build123d**：本机已安装则真实执行（隔离沙箱子进程 + 真实 STEP/STL 导出 + 字节/SHA-256），
    ``mocked_runner=False``、``execution_kind="real_sandboxed_build123d_subprocess"``；
  * **FreeCAD / Blender / OpenSCAD / CadQuery / SolidWorks / AutoCAD / ffmpeg**：
    未安装或未授权（未在真机逐项验证驱动）时一律返回
    ``available=false`` + ``code="ADAPTER_UNAVAILABLE"`` + ``http_status=503``；
  * 任何注入/mock runner（单测用）的结果都强制标注 ``mocked_runner=True``、
    ``execution_kind="injected_mock_runner"``、``real_machine_executed=False``，
    **绝不冒充真机执行**。
"""

from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from ais.local_connector.audit import ExecutionAuditLog, sha256_hex
from ais.local_connector.errors import (
    ADAPTER_UNAVAILABLE,
    ConnectorError,
    EXEC_FAILED,
    INVALID_REQUEST,
    UNKNOWN_SOFTWARE,
    http_status_for,
)
from ais.local_connector.models import (
    canonical_format,
    export_model_bytes,
    open_model as _open_model_file,
    save_model as _save_model_file,
)
from ais.local_connector.probe import (
    PROBE_MODE_INJECTED,
    SoftwareProbeResult,
    canonical_name,
    probe_software,
)
from ais.local_connector.sandbox import execute_script_sandboxed

MOCK_RUNNER_NOTE = (
    "注入的模拟 runner 输出：仅用于契约/单元测试，绝不代表本机已安装、已授权或已真实执行该软件。"
)
REAL_MACHINE_UNAVAILABLE_REASON = "runner_not_authorized_requires_real_machine_verification"


def _base_fields(software: str, operation: str) -> dict[str, Any]:
    return {"software": software, "operation": operation}


def _error_envelope(
    software: str,
    operation: str,
    exc: ConnectorError,
    *,
    installed: bool | None = None,
    available: bool = False,
    mocked_runner: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = exc.to_result(software=software, operation=operation)
    result.update(
        {
            "installed": installed,
            "available": bool(available),
            "mocked_runner": bool(mocked_runner),
        }
    )
    if extra:
        result.update(extra)
    return result


def _success_envelope(
    software: str,
    operation: str,
    payload: Mapping[str, Any],
    *,
    installed: bool,
    available: bool,
    mocked_runner: bool,
    execution_kind: str,
    adapter: str,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": True,
        "http_status": 200,
        "software": software,
        "operation": operation,
        "installed": bool(installed),
        "available": bool(available),
        "mocked_runner": bool(mocked_runner),
        "execution_kind": execution_kind,
        "adapter": adapter,
    }
    for key, value in payload.items():
        result[key] = value
    if mocked_runner:
        result["real_machine_executed"] = False
        result["note"] = MOCK_RUNNER_NOTE
    return result


class LocalSoftwareAdapter:
    """统一本地软件适配器基类（子类实现 probe / execute_script / open_model / save_model / export_model）。"""

    software: str = ""
    adapter_name: str = "LocalSoftwareAdapter"

    def probe(self) -> dict[str, Any]:  # pragma: no cover - 接口声明
        raise NotImplementedError

    def execute_script(self, script: str, **kwargs: Any) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def open_model(self, path: str, **kwargs: Any) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def save_model(self, content: bytes, **kwargs: Any) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError

    def export_model(self, source: Any, target_format: str, **kwargs: Any) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError


class Build123dAdapter(LocalSoftwareAdapter):
    """build123d 真实适配器：沙箱真实执行建模脚本 + 真实 STEP/STL/OBJ/GLB 模型闭环。"""

    software = "build123d"
    adapter_name = "Build123dAdapter"

    def __init__(
        self,
        *,
        runner: Callable[[str, dict[str, Any]], Mapping[str, Any]] | None = None,
        audit_log: ExecutionAuditLog | None = None,
    ) -> None:
        self._runner = runner
        self.audit_log = audit_log if audit_log is not None else ExecutionAuditLog()

    # ------------------------------------------------------------------ #
    def _live_probe(self) -> SoftwareProbeResult:
        return probe_software("build123d")

    def probe(self) -> dict[str, Any]:
        record = self._live_probe()
        out = record.to_dict()
        out["ok"] = True
        out["http_status"] = 200
        out["adapter"] = self.adapter_name
        return out

    def _mock_call(self, operation: str, request: dict[str, Any]) -> dict[str, Any]:
        assert self._runner is not None
        try:
            raw = self._runner(operation, request)
        except Exception as exc:  # noqa: BLE001
            err = ConnectorError(EXEC_FAILED, f"injected mock runner raised {type(exc).__name__}", reasons=["mock_runner_error"])
            entry = self.audit_log.append(
                {
                    "software": self.software,
                    "operation": operation,
                    "status": "error",
                    "error_code": EXEC_FAILED,
                    "mocked_runner": True,
                }
            )
            return _error_envelope(
                self.software,
                operation,
                err,
                installed=True,
                available=True,
                mocked_runner=True,
                extra={
                    "execution_kind": "injected_mock_runner",
                    "real_machine_executed": False,
                    "note": MOCK_RUNNER_NOTE,
                    "audit": {"seq": entry["seq"], "entry_hash": entry["entry_hash"]},
                },
            )
        payload = dict(raw or {})
        ok = bool(payload.get("ok", True))
        entry = self.audit_log.append(
            {
                "software": self.software,
                "operation": operation,
                "status": "ok" if ok else "error",
                "error_code": None if ok else payload.get("code"),
                "mocked_runner": True,
                "request_sha256": sha256_hex(str(sorted(request.keys())) + repr(sorted(request.items()))[:4000]),
            }
        )
        if not ok:
            code = str(payload.get("code") or "MOCK_RUNNER_FAILED")
            err = ConnectorError(code, str(payload.get("message") or "mock runner returned ok=false"))
            out = _error_envelope(
                self.software,
                operation,
                err,
                installed=True,
                available=True,
                mocked_runner=True,
                extra={"execution_kind": "injected_mock_runner", "real_machine_executed": False, "note": MOCK_RUNNER_NOTE},
            )
            out.update({k: v for k, v in payload.items() if k not in out})
            out["mocked_runner"] = True
            out["real_machine_executed"] = False
            out["execution_kind"] = "injected_mock_runner"
            out["note"] = MOCK_RUNNER_NOTE
            out["audit"] = {"seq": entry["seq"], "entry_hash": entry["entry_hash"]}
            return out
        out = _success_envelope(
            self.software,
            operation,
            payload,
            installed=True,
            available=True,
            mocked_runner=True,
            execution_kind="injected_mock_runner",
            adapter=self.adapter_name,
        )
        out["mocked_runner"] = True
        out["real_machine_executed"] = False
        out["note"] = MOCK_RUNNER_NOTE
        out["audit"] = {"seq": entry["seq"], "entry_hash": entry["entry_hash"]}
        return out

    def _unavailable(self, operation: str, record: SoftwareProbeResult) -> dict[str, Any]:
        err = ConnectorError(
            ADAPTER_UNAVAILABLE,
            "build123d 主引擎在本机不可用，无法执行该操作",
            reasons=list(record.reasons) or ["build123d_not_installed"],
        )
        return _error_envelope(
            self.software,
            operation,
            err,
            installed=bool(record.installed),
            available=False,
            mocked_runner=False,
            extra={"execution_kind": "unavailable", "real_machine_executed": False},
        )

    # ------------------------------------------------------------------ #
    def execute_script(
        self,
        script: str,
        *,
        params: Mapping[str, Any] | None = None,
        formats: Sequence[str] = ("step", "stl"),
        timeout_s: float = 60.0,
        work_root: str | None = None,
        keep_workdir: bool = False,
    ) -> dict[str, Any]:
        if self._runner is not None:
            return self._mock_call(
                "execute_script",
                {"script": script, "params": dict(params or {}), "formats": list(formats), "timeout_s": timeout_s},
            )
        record = self._live_probe()
        if not record.installed or not record.available:
            return self._unavailable("execute_script", record)
        try:
            result = execute_script_sandboxed(
                script,
                params=params,
                formats=formats,
                timeout_s=timeout_s,
                work_root=work_root,
                audit_log=self.audit_log,
                keep_workdir=keep_workdir,
            )
        except ConnectorError as exc:
            return _error_envelope(
                self.software,
                "execute_script",
                exc,
                installed=True,
                available=True,
                mocked_runner=False,
                extra={"execution_kind": "real_sandboxed_build123d_subprocess", "real_machine_executed": True},
            )
        return _success_envelope(
            self.software,
            "execute_script",
            result,
            installed=True,
            available=True,
            mocked_runner=False,
            execution_kind="real_sandboxed_build123d_subprocess",
            adapter=self.adapter_name,
        )

    def open_model(
        self,
        path: str,
        *,
        root: str,
        max_dimension_mm: float | None = None,
        max_bytes: int | None = None,
    ) -> dict[str, Any]:
        if self._runner is not None:
            return self._mock_call("open_model", {"path": path, "root": root})
        record = self._live_probe()
        if not record.installed or not record.available:
            return self._unavailable("open_model", record)
        try:
            result = _open_model_file(path, root=root, max_dimension_mm=max_dimension_mm, max_bytes=max_bytes)
        except ConnectorError as exc:
            if exc.code != ADAPTER_UNAVAILABLE:
                self.audit_log.append(
                    {
                        "software": self.software,
                        "operation": "open_model",
                        "status": "error",
                        "error_code": exc.code,
                        "mocked_runner": False,
                    }
                )
            return _error_envelope(
                self.software,
                "open_model",
                exc,
                installed=True,
                available=True,
                mocked_runner=False,
                extra={"execution_kind": "real_local_file_io", "real_machine_executed": False},
            )
        entry = self.audit_log.append(
            {
                "software": self.software,
                "operation": "open_model",
                "status": "ok",
                "format": result.get("format"),
                "sha256": result.get("sha256"),
                "size_bytes": result.get("size_bytes"),
                "mocked_runner": False,
            }
        )
        result = dict(result)
        result["audit"] = {"seq": entry["seq"], "entry_hash": entry["entry_hash"]}
        result["audit_chain_ok"] = bool(self.audit_log.verify())
        return _success_envelope(
            self.software,
            "open_model",
            result,
            installed=True,
            available=True,
            mocked_runner=False,
            execution_kind="real_local_file_io",
            adapter=self.adapter_name,
        )

    def save_model(
        self,
        content: bytes,
        *,
        root: str,
        destination: str,
        format: str | None = None,
        max_dimension_mm: float | None = None,
        max_bytes: int | None = None,
    ) -> dict[str, Any]:
        if self._runner is not None:
            return self._mock_call("save_model", {"root": root, "destination": destination, "format": format})
        record = self._live_probe()
        if not record.installed or not record.available:
            return self._unavailable("save_model", record)
        try:
            result = _save_model_file(
                content,
                root=root,
                destination=destination,
                format=format,
                max_dimension_mm=max_dimension_mm,
                max_bytes=max_bytes,
            )
        except ConnectorError as exc:
            self.audit_log.append(
                {
                    "software": self.software,
                    "operation": "save_model",
                    "status": "error",
                    "error_code": exc.code,
                    "mocked_runner": False,
                }
            )
            return _error_envelope(
                self.software,
                "save_model",
                exc,
                installed=True,
                available=True,
                mocked_runner=False,
                extra={"execution_kind": "real_local_file_io", "real_machine_executed": False},
            )
        entry = self.audit_log.append(
            {
                "software": self.software,
                "operation": "save_model",
                "status": "ok",
                "format": result.get("format"),
                "destination": result.get("destination"),
                "sha256": result.get("sha256"),
                "size_bytes": result.get("size_bytes"),
                "atomic": True,
                "mocked_runner": False,
            }
        )
        result = dict(result)
        result["audit"] = {"seq": entry["seq"], "entry_hash": entry["entry_hash"]}
        result["audit_chain_ok"] = bool(self.audit_log.verify())
        return _success_envelope(
            self.software,
            "save_model",
            result,
            installed=True,
            available=True,
            mocked_runner=False,
            execution_kind="real_local_file_io",
            adapter=self.adapter_name,
        )

    def export_model(
        self,
        source: Any,
        target_format: str,
        *,
        source_format: str | None = None,
        root: str | None = None,
        destination: str | None = None,
        max_dimension_mm: float | None = None,
    ) -> dict[str, Any]:
        if self._runner is not None:
            return self._mock_call("export_model", {"target_format": target_format, "source_format": source_format})
        record = self._live_probe()
        if not record.installed or not record.available:
            return self._unavailable("export_model", record)
        try:
            raw, src_fmt = _extract_source_bytes(source, source_format)
            result = export_model_bytes(raw, src_fmt, target_format, max_dimension_mm=max_dimension_mm)
            saved: dict[str, Any] | None = None
            if destination is not None:
                if root is None:
                    raise ConnectorError(INVALID_REQUEST, "root is required when destination is given", reasons=["missing_root"])
                saved = _save_model_file(
                    result["content"],
                    root=root,
                    destination=destination,
                    format=result["target_format"],
                    max_dimension_mm=max_dimension_mm,
                )
                result["destination"] = saved["destination"]
                result["atomic_saved"] = True
        except ConnectorError as exc:
            self.audit_log.append(
                {
                    "software": self.software,
                    "operation": "export_model",
                    "status": "error",
                    "error_code": exc.code,
                    "mocked_runner": False,
                }
            )
            return _error_envelope(
                self.software,
                "export_model",
                exc,
                installed=True,
                available=True,
                mocked_runner=False,
                extra={"execution_kind": "real_local_file_io", "real_machine_executed": False},
            )
        entry = self.audit_log.append(
            {
                "software": self.software,
                "operation": "export_model",
                "status": "ok",
                "source_format": result.get("source_format"),
                "target_format": result.get("target_format"),
                "sha256": result.get("sha256"),
                "size_bytes": result.get("size_bytes"),
                "mocked_runner": False,
            }
        )
        result = dict(result)
        result["audit"] = {"seq": entry["seq"], "entry_hash": entry["entry_hash"]}
        result["audit_chain_ok"] = bool(self.audit_log.verify())
        return _success_envelope(
            self.software,
            "export_model",
            result,
            installed=True,
            available=True,
            mocked_runner=False,
            execution_kind="real_local_file_io",
            adapter=self.adapter_name,
        )


def _extract_source_bytes(source: Any, source_format: str | None) -> tuple[bytes, str]:
    """从字节 / 打开结果 / 建模执行结果中取出真实源字节与源格式。"""
    if isinstance(source, (bytes, bytearray, memoryview)):
        if source_format is None:
            raise ConnectorError(INVALID_REQUEST, "source_format is required when source is raw bytes", reasons=["missing_source_format"])
        return bytes(source), canonical_format(source_format)
    if isinstance(source, Mapping):
        if "content" in source and isinstance(source["content"], (bytes, bytearray, memoryview)):
            fmt = source_format or source.get("format") or source.get("target_format")
            if not fmt:
                raise ConnectorError(INVALID_REQUEST, "cannot determine source format from source mapping", reasons=["missing_source_format"])
            return bytes(source["content"]), canonical_format(str(fmt))
        artifacts = source.get("artifacts")
        if isinstance(artifacts, Mapping) and artifacts:
            fmt = source_format
            if fmt is None:
                if len(artifacts) == 1:
                    fmt = next(iter(artifacts.keys()))
                else:
                    raise ConnectorError(
                        INVALID_REQUEST,
                        "source has multiple artifacts; specify source_format explicitly",
                        reasons=["ambiguous_source_format"],
                        details={"available_formats": sorted(str(k) for k in artifacts.keys())},
                    )
            art = artifacts.get(fmt) or artifacts.get(str(fmt).lower())
            if not isinstance(art, Mapping) or not isinstance(art.get("content"), (bytes, bytearray, memoryview)):
                raise ConnectorError(INVALID_REQUEST, f"artifact {fmt!r} not present in source result", reasons=["artifact_missing"])
            return bytes(art["content"]), canonical_format(str(fmt))
        if isinstance(source.get("content"), str) and source.get("format"):
            return str(source["content"]).encode("utf-8"), canonical_format(str(source["format"]))
    raise ConnectorError(INVALID_REQUEST, "unsupported source object for export_model", reasons=["bad_source"])


class ExternalSoftwareAdapter(LocalSoftwareAdapter):
    """外部软件适配器（FreeCAD / Blender / OpenSCAD / CadQuery / SolidWorks / AutoCAD / ffmpeg）。

    未安装或未授权 → 全部方法诚实返回 ``ADAPTER_UNAVAILABLE``（503）；
    注入 mock runner 时结果强制 ``mocked_runner=True``，不冒充真机。
    """

    adapter_name = "ExternalSoftwareAdapter"

    def __init__(
        self,
        software: str,
        *,
        runner: Callable[[str, dict[str, Any]], Mapping[str, Any]] | None = None,
        probe_kwargs: dict[str, Any] | None = None,
        audit_log: ExecutionAuditLog | None = None,
    ) -> None:
        self.software = canonical_name(software)
        self._runner = runner
        self._probe_kwargs = dict(probe_kwargs or {})
        self.audit_log = audit_log if audit_log is not None else ExecutionAuditLog()

    def _probe_record(self) -> SoftwareProbeResult:
        return probe_software(self.software, **self._probe_kwargs)

    def probe(self) -> dict[str, Any]:
        record = self._probe_record()
        out = record.to_dict()
        out["ok"] = True
        out["http_status"] = 200
        out["adapter"] = self.adapter_name
        return out

    def _mock_call(self, operation: str, request: dict[str, Any]) -> dict[str, Any]:
        assert self._runner is not None
        entry_payload = {
            "software": self.software,
            "operation": operation,
            "mocked_runner": True,
            "status": "error",
        }
        try:
            raw = self._runner(operation, request)
        except Exception as exc:  # noqa: BLE001
            err = ConnectorError(EXEC_FAILED, f"injected mock runner raised {type(exc).__name__}", reasons=["mock_runner_error"])
            entry = self.audit_log.append({**entry_payload, "error_code": EXEC_FAILED})
            out = _error_envelope(
                self.software,
                operation,
                err,
                installed=True,
                available=True,
                mocked_runner=True,
                extra={"execution_kind": "injected_mock_runner", "real_machine_executed": False, "note": MOCK_RUNNER_NOTE},
            )
            out["audit"] = {"seq": entry["seq"], "entry_hash": entry["entry_hash"]}
            return out
        payload = dict(raw or {})
        ok = bool(payload.get("ok", True))
        entry = self.audit_log.append({**entry_payload, "status": "ok" if ok else "error"})
        if not ok:
            code = str(payload.get("code") or "MOCK_RUNNER_FAILED")
            err = ConnectorError(code, str(payload.get("message") or "mock runner returned ok=false"))
            out = _error_envelope(
                self.software,
                operation,
                err,
                installed=True,
                available=True,
                mocked_runner=True,
                extra={"execution_kind": "injected_mock_runner", "real_machine_executed": False, "note": MOCK_RUNNER_NOTE},
            )
            out.update({k: v for k, v in payload.items() if k not in out})
            out["mocked_runner"] = True
            out["real_machine_executed"] = False
            out["execution_kind"] = "injected_mock_runner"
            out["note"] = MOCK_RUNNER_NOTE
            out["audit"] = {"seq": entry["seq"], "entry_hash": entry["entry_hash"]}
            return out
        out = _success_envelope(
            self.software,
            operation,
            payload,
            installed=True,
            available=True,
            mocked_runner=True,
            execution_kind="injected_mock_runner",
            adapter=self.adapter_name,
        )
        out["mocked_runner"] = True
        out["real_machine_executed"] = False
        out["execution_kind"] = "injected_mock_runner"
        out["note"] = MOCK_RUNNER_NOTE
        out["audit"] = {"seq": entry["seq"], "entry_hash": entry["entry_hash"]}
        out["audit_chain_ok"] = bool(self.audit_log.verify())
        return out

    def _unavailable(self, operation: str, record: SoftwareProbeResult) -> dict[str, Any]:
        if not record.installed:
            reasons = list(record.reasons) or [f"{self.software.lower()}_not_installed"]
            message = (
                f"{self.software} 未在本机检测到（{', '.join(reasons)}）；"
                "本适配器不会假装已安装或已执行，返回 503 ADAPTER_UNAVAILABLE。"
            )
            installed = False
        else:
            reasons = [REAL_MACHINE_UNAVAILABLE_REASON]
            message = (
                f"本机探测到 {self.software}（version={record.version or 'unknown'}），"
                "但尚未在真机授权/逐项验证驱动链路，仍诚实返回 503 ADAPTER_UNAVAILABLE；"
                "等待装机与用户点头后在真机验证。"
            )
            installed = True
        err = ConnectorError(ADAPTER_UNAVAILABLE, message, reasons=reasons)
        entry = self.audit_log.append(
            {
                "software": self.software,
                "operation": operation,
                "status": "unavailable",
                "error_code": ADAPTER_UNAVAILABLE,
                "reasons": reasons,
                "mocked_runner": False,
            }
        )
        return _error_envelope(
            self.software,
            operation,
            err,
            installed=installed,
            available=False,
            mocked_runner=False,
            extra={
                "execution_kind": "unavailable",
                "real_machine_executed": False,
                "probe_version": record.version,
                "probe_status": record.status,
                "audit": {"seq": entry["seq"], "entry_hash": entry["entry_hash"]},
            },
        )

    def execute_script(self, script: str, **kwargs: Any) -> dict[str, Any]:
        if self._runner is not None:
            return self._mock_call("execute_script", {"script": script, **{k: v for k, v in kwargs.items() if k != "root"}})
        return self._unavailable("execute_script", self._probe_record())

    def open_model(self, path: str, **kwargs: Any) -> dict[str, Any]:
        if self._runner is not None:
            return self._mock_call("open_model", {"path": path})
        return self._unavailable("open_model", self._probe_record())

    def save_model(self, content: bytes, **kwargs: Any) -> dict[str, Any]:
        if self._runner is not None:
            return self._mock_call("save_model", {"destination": kwargs.get("destination")})
        return self._unavailable("save_model", self._probe_record())

    def export_model(self, source: Any, target_format: str, **kwargs: Any) -> dict[str, Any]:
        if self._runner is not None:
            return self._mock_call("export_model", {"target_format": target_format})
        return self._unavailable("export_model", self._probe_record())


def get_adapter(
    name: str,
    *,
    runner: Callable[[str, dict[str, Any]], Mapping[str, Any]] | None = None,
    probe_kwargs: dict[str, Any] | None = None,
    audit_log: ExecutionAuditLog | None = None,
) -> LocalSoftwareAdapter:
    """按软件名获取统一适配器（8 款软件；未知名称抛 ``ConnectorError(UNKNOWN_SOFTWARE)``）。"""
    try:
        canonical = canonical_name(name)
    except ValueError:
        raise ConnectorError(
            UNKNOWN_SOFTWARE,
            f"unknown software {name!r}; allowed: 8 catalog entries",
            reasons=["unknown_software"],
        ) from None
    if canonical == "build123d":
        return Build123dAdapter(runner=runner, audit_log=audit_log)
    return ExternalSoftwareAdapter(canonical, runner=runner, probe_kwargs=probe_kwargs, audit_log=audit_log)


def get_all_adapters(
    *,
    runner: Callable[[str, dict[str, Any]], Mapping[str, Any]] | None = None,
    audit_log: ExecutionAuditLog | None = None,
) -> dict[str, LocalSoftwareAdapter]:
    from ais.local_connector.probe import SOFTWARE_NAMES

    return {name: get_adapter(name, runner=runner, audit_log=audit_log) for name in SOFTWARE_NAMES}


def to_http(result: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    """把统一信封映射为 HTTP 风格 ``(status_code, body)``（503 适配器不可用 / 200 成功 / 4xx 5xx 错误）。"""
    status = result.get("http_status")
    if not isinstance(status, int):
        status = 200 if result.get("ok") else http_status_for(str(result.get("code") or ""))
    return status, dict(result)


__all__ = [
    "MOCK_RUNNER_NOTE",
    "REAL_MACHINE_UNAVAILABLE_REASON",
    "Build123dAdapter",
    "ExternalSoftwareAdapter",
    "LocalSoftwareAdapter",
    "get_adapter",
    "get_all_adapters",
    "to_http",
]
