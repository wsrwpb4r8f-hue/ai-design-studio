"""E3 本地连接器：执行脚本安全沙箱与审计（零 shell、白名单命令、最小 env、超时强杀）。

隔离层次（复用仓内既有 ``ais.sandbox.runner`` 受限执行器 + ``ais.engines.contract``
受控子进程执行器）：

  1. **命令白名单**：只允许 :data:`COMMAND_WHITELIST` 里的固定命令模板
     （``python_sandbox_runner`` → ``[sys.executable, "-B", <runner.py>, ...]``），
     任何未在白名单里的命令名 → ``COMMAND_NOT_ALLOWED``（403）；argv 为列表，
     ``subprocess.Popen`` 不传 ``shell=True``；
  2. **最小环境变量**：只保留固定 PATH / LANG / HOME=workdir / TMPDIR 等；父进程的
     API Key、令牌等变量一律不透传（只额外注入 build123d 所在的 site 目录到
     PYTHONPATH，使隔离进程能找到已安装的仓内既有依赖）；结果只记录 env 键名；
  3. **超时强杀**：独立会话/进程组运行，超时 ``killpg(SIGKILL)`` 整组（复用
     ``run_isolated_subprocess``），返回 ``EXEC_TIMEOUT``；
  4. **路径穿越 / 符号链接防护**：脚本、参数、产物、审计文件全部落在任务工作目录内，
     相对路径逐段检查符号链接与 realpath 逃逸（``ensure_within_root``）；
  5. **脚本指纹与审计**：每次执行记录脚本 SHA-256、参数 SHA-256、耗时、状态、错误码、
     产物 SHA-256、子进程环境变量键名、被拦截事件，写入哈希链审计日志；
  6. 受限执行器内部另有：白名单 import / 受限 builtins / ``sys.addaudithook`` 拦截
     socket、子进程、越界文件读写（脚本尝试联网 → ``EXEC_NETWORK_BLOCKED``）。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from ais.engines.contract import (
    minimal_subprocess_env,
    run_isolated_subprocess,
    validate_timeout,
)
from ais.local_connector.audit import ExecutionAuditLog, sha256_hex
from ais.local_connector.errors import (
    COMMAND_NOT_ALLOWED,
    ConnectorError,
    EXEC_CRASH,
    EXEC_FAILED,
    EXEC_FS_BLOCKED,
    EXEC_NETWORK_BLOCKED,
    EXEC_SUBPROCESS_BLOCKED,
    EXEC_TIMEOUT,
    EXPORT_FAILED,
    IMPORT_BLOCKED,
    INVALID_REQUEST,
    SCRIPT_TOO_LARGE,
    UNSUPPORTED_FORMAT,
)
from ais.local_connector.pathsafe import ensure_within_root

REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = REPO_ROOT / "ais" / "sandbox" / "runner.py"

MAX_SCRIPT_BYTES = 200_000
ALLOWED_ARTIFACT_FORMATS: tuple[str, ...] = ("step", "stl")

#: 白名单命令模板：键是逻辑命令名，值是固定可执行文件 + 固定参数生成器。
COMMAND_WHITELIST: dict[str, dict[str, Any]] = {
    "python_sandbox_runner": {
        "executable": "python",  # 运行期解析为 sys.executable（固定解释器，不接受调用方覆盖）
        "fixed_flags": ("-B",),
        "entry": "ais/sandbox/runner.py",
        "args": ("--workdir", "--script", "--params", "--out", "--formats"),
        "shell": False,
    }
}

#: 沙箱子进程环境变量键名白名单（仅键名；值由 ``minimal_child_env`` 构造）。
CHILD_ENV_ALLOWED_KEYS: tuple[str, ...] = (
    "HOME",
    "LANG",
    "LC_ALL",
    "PATH",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONHASHSEED",
    "PYTHONPATH",
    "PYTHONNOUSERSITE",
    "TEMP",
    "TMP",
    "TMPDIR",
)


def build123d_site_dirs() -> list[str]:
    """定位已安装 build123d 的 site 目录（只用于让隔离解释器找到既有依赖；不写入结果）。"""
    try:
        spec = importlib.util.find_spec("build123d")
    except Exception:
        return []
    if spec is None:
        return []
    origin = getattr(spec, "origin", None)
    if isinstance(origin, str) and origin:
        pkg_dir = os.path.dirname(origin)
        site_dir = os.path.dirname(pkg_dir)
        if os.path.isdir(site_dir):
            return [site_dir]
    locs = getattr(spec, "submodule_search_locations", None)
    if locs:
        for loc in locs:
            parent = os.path.dirname(str(loc))
            if os.path.isdir(parent):
                return [parent]
    return []


def minimal_child_env(
    workdir: str,
    *,
    site_dirs: Sequence[str] | None = None,
    parent_env: Mapping[str, str] | None = None,
    platform_system: str | None = None,
) -> dict[str, str]:
    """最小子进程环境：固定白名单（绝不透传父进程 API Key/令牌），额外仅注入 site 目录。"""
    env = minimal_subprocess_env(workdir, platform_system=platform_system, parent_env=parent_env)
    dirs = list(site_dirs) if site_dirs is not None else build123d_site_dirs()
    dirs = [d for d in dirs if isinstance(d, str) and os.path.isdir(d)]
    if dirs:
        env["PYTHONPATH"] = os.pathsep.join(dirs)
    env.pop("PYTHONSTARTUP", None)
    return {k: v for k, v in env.items() if k in CHILD_ENV_ALLOWED_KEYS}


def validate_command_kind(kind: str) -> str:
    """白名单命令校验；不在白名单 → ``COMMAND_NOT_ALLOWED``（403），绝不执行用户给的字符串。"""
    if not isinstance(kind, str) or kind not in COMMAND_WHITELIST:
        raise ConnectorError(
            COMMAND_NOT_ALLOWED,
            f"command {kind!r} is not in the whitelist {sorted(COMMAND_WHITELIST)}",
            reasons=["command_not_whitelisted"],
            details={"allowed": sorted(COMMAND_WHITELIST)},
        )
    return kind


def build_whitelisted_command(
    kind: str,
    *,
    workdir: str,
    script_path: str,
    params_path: str,
    out_name: str = "result.json",
    formats: Sequence[str] = ("step", "stl"),
) -> list[str]:
    """按白名单模板生成 argv 列表（无 shell、无用户可拼接的命令字符串）。"""
    validate_command_kind(kind)
    template = COMMAND_WHITELIST[kind]
    argv = [
        sys.executable,
        *template["fixed_flags"],
        str(RUNNER_PATH),
        "--workdir",
        workdir,
        "--script",
        script_path,
        "--params",
        params_path,
        "--out",
        out_name,
        "--formats",
        ",".join(str(f) for f in formats),
    ]
    return argv


def _sanitize_text(text: Any, roots: Sequence[str]) -> str:
    """把错误/回溯文本里的本机绝对目录替换为 ``<redacted>``。"""
    out = str(text or "")
    for root in roots:
        if root and isinstance(root, str) and len(root) > 1:
            out = out.replace(root, "<redacted>")
            real = os.path.realpath(root)
            if real != root:
                out = out.replace(real, "<redacted>")
    home = os.path.expanduser("~")
    if home and home not in ("~", "/"):
        out = out.replace(home, "<redacted>")
    if sys.prefix and sys.prefix not in ("/", "~"):
        out = out.replace(sys.prefix, "<redacted>")
    # 其余 POSIX / Windows 绝对路径一律脱敏（如被拦截的越界读写路径）。
    out = re.sub(r"(?<![\w<])/(?:[^\s'\"`,;:()\[\]{}<>]+)", "<redacted-path>", out)
    out = re.sub(r"[A-Za-z]:\\[^\s'\"`,;:()\[\]{}<>]+", "<redacted-path>", out)
    return out


def _normalize_formats(formats: Sequence[str] | str) -> list[str]:
    if isinstance(formats, str):
        items = [f.strip().lower() for f in formats.split(",") if f.strip()]
    elif isinstance(formats, (list, tuple, set)):
        items = [str(f).strip().lower() for f in formats if str(f).strip()]
    else:
        raise ConnectorError(INVALID_REQUEST, "formats must be a sequence of format names", reasons=["bad_formats"])
    if not items:
        raise ConnectorError(INVALID_REQUEST, "formats must not be empty", reasons=["empty_formats"])
    bad = [f for f in items if f not in ALLOWED_ARTIFACT_FORMATS]
    if bad:
        raise ConnectorError(
            UNSUPPORTED_FORMAT,
            f"unsupported artifact format(s) {bad}; allowed: {list(ALLOWED_ARTIFACT_FORMATS)}",
            reasons=["artifact_format_not_allowed"],
        )
    return list(dict.fromkeys(items))


def _safe_read_bytes(workdir: str, name: str, *, must_exist_code: str = EXPORT_FAILED) -> bytes:
    resolved = ensure_within_root(workdir, name, must_exist=True, error_code_not_found=must_exist_code)
    try:
        with open(resolved, "rb") as fh:
            return fh.read()
    except OSError:
        raise ConnectorError(must_exist_code, f"failed to read sandbox artifact: {name!r}") from None


def execute_script_sandboxed(
    script: str,
    *,
    params: Mapping[str, Any] | None = None,
    formats: Sequence[str] = ("step", "stl"),
    timeout_s: float = 60.0,
    work_root: str | os.PathLike[str] | None = None,
    audit_log: ExecutionAuditLog | None = None,
    keep_workdir: bool = False,
    site_dirs: Sequence[str] | None = None,
    command_kind: str = "python_sandbox_runner",
) -> dict[str, Any]:
    """在安全沙箱中执行 build123d 参数化建模脚本并导出 STEP/STL（真实子进程）。

    返回真实产物字节（``artifacts[fmt]["content"]``）、大小、SHA-256 与几何指标；
    失败抛 :class:`ConnectorError`（已写审计记录）。
    """
    validate_command_kind(command_kind)
    if not isinstance(script, str) or not script.strip():
        raise ConnectorError(INVALID_REQUEST, "script must be a non-empty string", reasons=["empty_script"])
    script_bytes = script.encode("utf-8")
    if len(script_bytes) > MAX_SCRIPT_BYTES:
        raise ConnectorError(
            SCRIPT_TOO_LARGE,
            f"script is too large ({len(script_bytes)} bytes > limit {MAX_SCRIPT_BYTES})",
            details={"size_bytes": len(script_bytes), "limit": MAX_SCRIPT_BYTES},
        )
    if params is not None and not isinstance(params, Mapping):
        raise ConnectorError(INVALID_REQUEST, "params must be a mapping or null", reasons=["bad_params"])
    try:
        params_dict = dict(params or {})
        params_json = json.dumps(params_dict, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        raise ConnectorError(INVALID_REQUEST, "params must be JSON-serializable", reasons=["params_not_json"]) from None
    fmt_list = _normalize_formats(formats)
    try:
        timeout = validate_timeout(timeout_s)
    except ValueError as exc:
        raise ConnectorError(INVALID_REQUEST, str(exc), reasons=["invalid_timeout"]) from None

    log = audit_log if audit_log is not None else ExecutionAuditLog()
    script_sha256 = sha256_hex(script_bytes)
    params_sha256 = sha256_hex(params_json)
    created_base = False
    if work_root is None:
        base_dir = tempfile.mkdtemp(prefix="ais-e3-run-")
        created_base = True
    else:
        base_dir = os.path.realpath(os.fspath(work_root))
        os.makedirs(base_dir, exist_ok=True)
        if not os.path.isdir(base_dir):
            raise ConnectorError(INVALID_REQUEST, "work_root is not a directory", reasons=["bad_work_root"])
    workdir = tempfile.mkdtemp(prefix="run-", dir=base_dir)
    workdir = os.path.realpath(workdir)
    roots_for_sanitize = [workdir, base_dir, str(REPO_ROOT)]

    audit_common: dict[str, Any] = {
        "software": "build123d",
        "operation": "execute_script",
        "script_sha256": script_sha256,
        "params_sha256": params_sha256,
        "formats": fmt_list,
        "command_kind": command_kind,
        "shell": False,
        "timeout_s": timeout,
        "mocked_runner": False,
    }

    def record(status: str, error_code: str | None, duration_s: float, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = {**audit_common, "status": status, "error_code": error_code, "duration_s": round(duration_s, 4)}
        if extra:
            payload.update(extra)
        entry = log.append(payload)
        return {"seq": entry["seq"], "entry_hash": entry["entry_hash"], "prev_hash": entry["prev_hash"]}

    start = __import__("time").perf_counter()
    try:
        # 工作目录内的相对路径（逐段检查符号链接；文件此时尚未创建）。
        script_path = ensure_within_root(workdir, "part.py")
        params_path = ensure_within_root(workdir, "params.json")
        with open(script_path, "w", encoding="utf-8") as fh:
            fh.write(script)
        with open(params_path, "w", encoding="utf-8") as fh:
            fh.write(params_json)

        argv = build_whitelisted_command(
            command_kind,
            workdir=workdir,
            script_path=script_path,
            params_path=params_path,
            out_name="result.json",
            formats=fmt_list,
        )
        env = minimal_child_env(workdir, site_dirs=site_dirs)
        outcome = run_isolated_subprocess(argv, workdir, env, timeout)
        duration = __import__("time").perf_counter() - start
        env_keys = sorted(env.keys())

        if outcome.timed_out:
            audit_ref = record(
                "error",
                EXEC_TIMEOUT,
                duration,
                {"env_keys": env_keys, "process_group_killed": bool(outcome.process_group_killed)},
            )
            raise ConnectorError(
                EXEC_TIMEOUT,
                f"sandbox script exceeded wall timeout {timeout:.3g}s and the process group was killed",
                reasons=["wall_timeout_process_group_killed"],
                details={
                    "timed_out": True,
                    "process_group_killed": bool(outcome.process_group_killed),
                    "duration_s": round(duration, 4),
                    "script_sha256": script_sha256,
                    "audit": audit_ref,
                    "env_keys": env_keys,
                },
            )
        if not outcome.launched:
            audit_ref = record("error", EXEC_FAILED, duration, {"env_keys": env_keys})
            raise ConnectorError(
                EXEC_FAILED,
                "sandbox process could not be launched",
                reasons=["sandbox_launch_failed"],
                details={"script_sha256": script_sha256, "audit": audit_ref, "env_keys": env_keys},
            )

        res_path = ensure_within_root(workdir, "result.json")
        if not os.path.exists(res_path):
            audit_ref = record(
                "error",
                EXEC_CRASH,
                duration,
                {"env_keys": env_keys, "returncode": outcome.returncode},
            )
            raise ConnectorError(
                EXEC_CRASH,
                f"sandbox runner produced no result.json (returncode={outcome.returncode})",
                reasons=["runner_crashed_without_result"],
                details={
                    "returncode": outcome.returncode,
                    "script_sha256": script_sha256,
                    "audit": audit_ref,
                    "env_keys": env_keys,
                },
            )
        try:
            with open(res_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception:
            audit_ref = record("error", EXEC_CRASH, duration, {"env_keys": env_keys})
            raise ConnectorError(
                EXEC_CRASH,
                "sandbox result.json is not valid JSON",
                reasons=["runner_result_unreadable"],
                details={"script_sha256": script_sha256, "audit": audit_ref},
            ) from None
        if not isinstance(raw, dict):
            audit_ref = record("error", EXEC_CRASH, duration, {"env_keys": env_keys})
            raise ConnectorError(
                EXEC_CRASH,
                "sandbox result.json has unexpected shape",
                reasons=["runner_result_unreadable"],
                details={"script_sha256": script_sha256, "audit": audit_ref},
            )
        blocked_events = [_sanitize_text(e, roots_for_sanitize) for e in (raw.get("blocked_events") or [])]

        if raw.get("ok") is not True:
            code = str(raw.get("error_code") or EXEC_CRASH)
            message = _sanitize_text(raw.get("message") or "sandbox script failed", roots_for_sanitize)
            excerpt = _sanitize_text(raw.get("traceback_excerpt") or "", roots_for_sanitize)
            audit_ref = record(
                "error",
                code,
                duration,
                {"env_keys": env_keys, "blocked_events": blocked_events, "returncode": outcome.returncode},
            )
            raise ConnectorError(
                code,
                message[:1000],
                reasons=["sandbox_script_error"],
                details={
                    "traceback_excerpt": excerpt[-2000:],
                    "blocked_events": blocked_events,
                    "script_sha256": script_sha256,
                    "params_used": raw.get("params_used") or {},
                    "audit": audit_ref,
                    "env_keys": env_keys,
                    "returncode": outcome.returncode,
                },
            )

        # 读取产物字节并做真实魔数复核。
        from ais.local_connector.models import sniff_format  # 延迟导入避免循环

        artifacts: dict[str, dict[str, Any]] = {}
        for fmt in fmt_list:
            filename = f"part.{fmt}"
            data = _safe_read_bytes(workdir, filename, must_exist_code=EXPORT_FAILED)
            if len(data) == 0:
                audit_ref = record("error", EXPORT_FAILED, duration, {"env_keys": env_keys})
                raise ConnectorError(
                    EXPORT_FAILED,
                    f"sandbox produced an empty {fmt.upper()} artifact",
                    reasons=["empty_artifact"],
                    details={"script_sha256": script_sha256, "audit": audit_ref},
                )
            detected = sniff_format(data)
            if detected != fmt:
                audit_ref = record("error", EXPORT_FAILED, duration, {"env_keys": env_keys})
                raise ConnectorError(
                    EXPORT_FAILED,
                    f"sandbox {fmt.upper()} artifact magic mismatch (detected {detected!r})",
                    reasons=["artifact_magic_mismatch"],
                    details={"script_sha256": script_sha256, "audit": audit_ref},
                )
            artifacts[fmt] = {
                "format": fmt,
                "filename": filename,
                "size_bytes": len(data),
                "sha256": sha256_hex(data),
                "content": data,
            }

        artifact_hashes = {fmt: artifacts[fmt]["sha256"] for fmt in artifacts}
        audit_ref = record(
            "ok",
            None,
            duration,
            {
                "env_keys": env_keys,
                "blocked_events": blocked_events,
                "artifact_sha256": artifact_hashes,
                "returncode": outcome.returncode,
            },
        )
        return {
            "ok": True,
            "operation": "execute_script",
            "http_status": 200,
            "software": "build123d",
            "mocked_runner": False,
            "execution_kind": "real_sandboxed_build123d_subprocess",
            "script_sha256": script_sha256,
            "params_sha256": params_sha256,
            "params_used": raw.get("params_used") or {},
            "artifacts": artifacts,
            "volume_mm3": raw.get("model_volume"),
            "area_mm2": raw.get("model_area"),
            "bbox_mm": raw.get("model_bbox_size"),
            "duration_s": round(duration, 4),
            "audit": audit_ref,
            "audit_chain_ok": bool(log.verify()),
            "env_keys": env_keys,
            "blocked_events": blocked_events,
            "sandbox": {
                "command_kind": command_kind,
                "shell": False,
                "isolated_session": True,
                "timeout_s": timeout,
                "wall_timeout_kill_process_group": True,
                "minimal_env": True,
                "env_keys": env_keys,
                "restricted_builtins": True,
                "import_whitelist": True,
                "audit_hook": True,
                "network_blocked_in_child": True,
                "artifact_formats": fmt_list,
            },
        }
    finally:
        if not keep_workdir:
            try:
                import shutil

                shutil.rmtree(workdir, ignore_errors=True)
                if created_base:
                    shutil.rmtree(base_dir, ignore_errors=True)
            except Exception:  # pragma: no cover
                pass


__all__ = [
    "ALLOWED_ARTIFACT_FORMATS",
    "CHILD_ENV_ALLOWED_KEYS",
    "COMMAND_WHITELIST",
    "MAX_SCRIPT_BYTES",
    "RUNNER_PATH",
    "build123d_site_dirs",
    "build_whitelisted_command",
    "execute_script_sandboxed",
    "minimal_child_env",
    "validate_command_kind",
]
