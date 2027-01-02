"""C6 本地项目 / 版本工作台引擎：不可变快照版本 + 命名分支 + diff + 安全回退。

纯 stdlib JSON 存储（零数据库、零新依赖、零外呼、零密钥），
与仓内既有模块互补而不重复造轮子：

  * ``ais/storage/project_store.py``：Phase 1 单链项目存储（``data/projects/<pid>/``，
    绑定生成流水线的 spec/STEP/STL 产物）。
  * ``ais/engineering/variant_workspace.py``：零件族多方案版本栈（会真跑 build123d
    构建、工程顾问与打分）。
  * **本模块**：通用的「项目 → 快照版本 → 命名分支」工作台，只负责结构化参数 /
    指标 / 检查摘要的持久化、对比与回退，不执行建模、不联网。

磁盘布局（根目录默认 ``./data/projects_workbench``，可用 ``AIS_PROJECTS_DIR`` 注入隔离）::

    <root>/
      <project_id>/
        project.json            项目元数据：名称、描述、分支头指针、归档（软删）状态
        versions/
          v1.json               不可变版本快照（含 content_hash = SHA-256）
          v2.json
          ...

设计要点
--------
* **版本不可变**：每个版本一条 JSON 快照，落盘后不再改写；分支只是指向某个
  ``version_id`` 的指针（``project.json.branches.<name>.head_version_id``）。
  版本号 ``v1, v2, …`` 在项目内全局单调递增（不按分支重置）。
* **哈希完整性**：每份快照的 ``content_hash`` 是对「除 content_hash 外的全部字段」
  做规范化 JSON（``sort_keys=True``、紧凑分隔符、UTF-8、拒绝 NaN/Inf）后的 SHA-256。
  读取时逐字段重算比对，任何改动都会命中 ``VERSION_CORRUPTED``（HTTP 409）。
  诚实边界：这能发现磁盘损坏与直接改字段的篡改；能改写文件的人也能重算哈希，
  它不是密钥签名，不防有意的全量伪造。
* **安全回退不销毁历史**：``rollback_to`` 复制目标版本的 ``params/metrics/checks``，
  在分支上**新增**一条回退快照（``rolled_back_from=<target>``、
  ``parent_version_id=<原分支头>``）；旧版本文件 100% 保留，可任意次回退 / 再向前切，
  回退快照本身也可以成为之后回退的目标。
* **原子写**：先写同目录临时文件 + ``flush`` + ``fsync``，再 ``os.replace`` 替换；
  失败时清理临时文件，不留下半截 JSON。
* **路径安全**：项目 ID / 分支名 / 版本 ID 白名单 + 显式拒收路径穿越
  （``PATH_TRAVERSAL_DETECTED`` 400）+ 符号链接逃逸拒收（``PATH_NOT_ALLOWED`` 403）。
* **软删只有归档**：``delete_project`` 只置 ``archived=True``，不删除任何文件；
  本模块不提供硬删除。
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import math
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

SCHEMA_VERSION = "1.0"
MODULE_NAME = "project_version_workbench"
ENV_PROJECTS_DIR = "AIS_PROJECTS_DIR"
DEFAULT_ROOT_DIRNAME = "projects_workbench"
DEFAULT_BRANCH = "main"
DEFAULT_AUTHOR = "local"

MAX_PROJECT_ID_LEN = 64
MAX_BRANCH_NAME_LEN = 64
MAX_PROJECT_NAME_LEN = 120
MAX_DESCRIPTION_LEN = 500
MAX_MESSAGE_LEN = 500
MAX_AUTHOR_LEN = 80
MAX_NOTE_LEN = 200
MAX_KEY_LEN = 100
MAX_STRING_LEN = 20_000
MAX_LIST_ITEMS = 10_000
MAX_DICT_KEYS = 5_000
MAX_JSON_DEPTH = 20
MAX_PARAMS_BYTES = 1_048_576
MAX_METRICS_KEYS = 200
MAX_CHECKS_KEYS = 200

CHECK_STATUSES = ("pass", "fail", "warn", "skipped", "unavailable")

_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_VERSION_ID_RE = re.compile(r"^v[1-9][0-9]{0,8}$")
_VERSION_FILE_RE = re.compile(r"^(v[1-9][0-9]{0,8})\.json$")
_TEXT_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_KEY_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

_LOCKS_GUARD = threading.Lock()
_ROOT_LOCKS: dict[str, threading.RLock] = {}


def _lock_for_root(root: Path) -> threading.RLock:
    """同一根目录上的所有 ``ProjectWorkbench`` 实例共享一把可重入锁。"""
    key = str(root)
    with _LOCKS_GUARD:
        lock = _ROOT_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _ROOT_LOCKS[key] = lock
        return lock


class WorkbenchError(Exception):
    """结构化工作台错误：``code`` 机器可读，``status_code`` 对应 HTTP 语义。"""

    def __init__(self, code: str, message: str, status_code: int = 422, **extra: Any):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = int(status_code)
        self.extra = {k: v for k, v in extra.items() if v is not None}

    def to_error(self) -> dict[str, Any]:
        body: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.extra:
            body.update(self.extra)
        return body


# --------------------------------------------------------------------------- #
# 基础校验与序列化
# --------------------------------------------------------------------------- #
def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_version_hash(record: Mapping[str, Any]) -> str:
    """对版本记录（不含 ``content_hash`` 字段）做 SHA-256。"""
    payload = {k: v for k, v in record.items() if k != "content_hash"}
    return _sha256_text(_canonical_json(payload))


def _reject_path_traversal(value: str, field: str) -> None:
    if any(sep in value for sep in ("/", "\\")) or ".." in value or "\x00" in value:
        raise WorkbenchError(
            "PATH_TRAVERSAL_DETECTED",
            f"{field} 含路径分隔符、'..' 或空字节，拒绝处理",
            400,
            field=field,
        )


def _validate_project_id(project_id: Any) -> str:
    if not isinstance(project_id, str) or not project_id:
        raise WorkbenchError("INVALID_PROJECT_ID", "project_id 必须是非空字符串", 400, field="project_id")
    _reject_path_traversal(project_id, "project_id")
    if len(project_id) > MAX_PROJECT_ID_LEN or not _PROJECT_ID_RE.match(project_id):
        raise WorkbenchError(
            "INVALID_PROJECT_ID",
            "project_id 仅允许字母、数字、下划线、连字符，长度 1–64，且以字母或数字开头",
            400,
            field="project_id",
        )
    return project_id


def _validate_branch_name(branch: Any) -> str:
    if not isinstance(branch, str) or not branch:
        raise WorkbenchError("INVALID_BRANCH_NAME", "分支名必须是非空字符串", 400, field="branch")
    _reject_path_traversal(branch, "branch")
    if len(branch) > MAX_BRANCH_NAME_LEN or not _BRANCH_RE.match(branch) or branch.endswith("."):
        raise WorkbenchError(
            "INVALID_BRANCH_NAME",
            "分支名仅允许字母、数字、下划线、连字符与点号，长度 1–64，以字母或数字开头且不以点号结尾",
            400,
            field="branch",
        )
    return branch


def _validate_version_id(version_id: Any) -> str:
    if not isinstance(version_id, str) or not version_id:
        raise WorkbenchError("INVALID_VERSION_ID", "version_id 必须是非空字符串", 400, field="version_id")
    _reject_path_traversal(version_id, "version_id")
    if not _VERSION_ID_RE.match(version_id):
        raise WorkbenchError("INVALID_VERSION_ID", "version_id 必须形如 v1、v2、…", 400, field="version_id")
    return version_id


def _validate_text(
    value: Any,
    field: str,
    code: str,
    max_len: int,
    *,
    allow_empty: bool = False,
    multiline: bool = False,
) -> str:
    if not isinstance(value, str):
        raise WorkbenchError(code, f"{field} 必须是字符串", 422, field=field)
    text = value.strip()
    if not allow_empty and not text:
        raise WorkbenchError(code, f"{field} 不能为空", 422, field=field)
    if len(text) > max_len:
        raise WorkbenchError(code, f"{field} 长度不得超过 {max_len} 字符", 422, field=field)
    if _TEXT_CTRL_RE.search(text) or (not multiline and ("\n" in text or "\r" in text)):
        raise WorkbenchError(code, f"{field} 不能包含控制字符", 422, field=field)
    return text


def _validate_json_value(value: Any, field: str, code: str, path: str = "$", depth: int = 0) -> None:
    if depth > MAX_JSON_DEPTH:
        raise WorkbenchError(code, f"{field} 嵌套深度超过上限 {MAX_JSON_DEPTH}", 422, field=field, path=path)
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, str):
        if len(value) > MAX_STRING_LEN:
            raise WorkbenchError(code, f"{field} 字符串超过 {MAX_STRING_LEN} 字符上限", 422, field=field, path=path)
        return
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise WorkbenchError(code, f"{field} 含非有限数值（NaN / Inf）", 422, field=field, path=path)
        return
    if isinstance(value, list):
        if len(value) > MAX_LIST_ITEMS:
            raise WorkbenchError(code, f"{field} 数组元素超过 {MAX_LIST_ITEMS} 上限", 422, field=field, path=path)
        for idx, item in enumerate(value):
            _validate_json_value(item, field, code, f"{path}[{idx}]", depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > MAX_DICT_KEYS:
            raise WorkbenchError(code, f"{field} 对象键数超过 {MAX_DICT_KEYS} 上限", 422, field=field, path=path)
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > MAX_KEY_LEN or _KEY_CTRL_RE.search(key):
                raise WorkbenchError(
                    code,
                    f"{field} 的字典键必须是非空字符串（≤ {MAX_KEY_LEN} 字符、无控制字符）",
                    422,
                    field=field,
                    path=path,
                )
            _validate_json_value(item, field, code, f"{path}.{key}", depth + 1)
        return
    raise WorkbenchError(
        code, f"{field} 含不可 JSON 序列化的值类型 {type(value).__name__}", 422, field=field, path=path
    )


def _validate_params(params: Any) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise WorkbenchError("INVALID_PARAMS", "params 必须是 JSON 对象（dict）", 422, field="params")
    _validate_json_value(params, "params", "INVALID_PARAMS")
    try:
        encoded = _canonical_json(params).encode("utf-8")
    except (TypeError, ValueError) as exc:  # pragma: no cover - 已由结构化校验拦截，双保险
        raise WorkbenchError("INVALID_PARAMS", f"params 无法序列化为 JSON：{exc}", 422, field="params")
    if len(encoded) > MAX_PARAMS_BYTES:
        raise WorkbenchError(
            "INVALID_PARAMS",
            f"params 序列化后 {len(encoded)} 字节，超过上限 {MAX_PARAMS_BYTES} 字节",
            422,
            field="params",
            bytes=len(encoded),
        )
    return copy.deepcopy(params)


def _validate_metrics(metrics: Any) -> dict[str, int | float]:
    if metrics is None:
        return {}
    if not isinstance(metrics, dict):
        raise WorkbenchError("INVALID_METRICS", "metrics 必须是 JSON 对象（key → 有限数值）", 422, field="metrics")
    if len(metrics) > MAX_METRICS_KEYS:
        raise WorkbenchError("INVALID_METRICS", f"metrics 键数超过上限 {MAX_METRICS_KEYS}", 422, field="metrics")
    out: dict[str, int | float] = {}
    for key, value in metrics.items():
        if not isinstance(key, str) or not key or len(key) > MAX_KEY_LEN or _KEY_CTRL_RE.search(key):
            raise WorkbenchError(
                "INVALID_METRICS", "metrics 的键必须是非空字符串（≤ 100 字符、无控制字符）", 422, field="metrics"
            )
        if not _is_number(value):
            raise WorkbenchError(
                "INVALID_METRICS",
                f"metrics[{key!r}] 必须是有限数值（int / float，非 bool），收到 {value!r}",
                422,
                field="metrics",
                key=key,
            )
        out[key] = value
    return out


def _validate_checks(checks: Any) -> dict[str, str]:
    if checks is None:
        return {}
    if not isinstance(checks, dict):
        raise WorkbenchError("INVALID_CHECKS", "checks 必须是 JSON 对象（检查名 → 状态）", 422, field="checks")
    if len(checks) > MAX_CHECKS_KEYS:
        raise WorkbenchError("INVALID_CHECKS", f"checks 键数超过上限 {MAX_CHECKS_KEYS}", 422, field="checks")
    out: dict[str, str] = {}
    for key, status in checks.items():
        if not isinstance(key, str) or not key or len(key) > MAX_KEY_LEN or _KEY_CTRL_RE.search(key):
            raise WorkbenchError(
                "INVALID_CHECKS", "checks 的键必须是非空字符串（≤ 100 字符、无控制字符）", 422, field="checks"
            )
        if not isinstance(status, str) or status not in CHECK_STATUSES:
            raise WorkbenchError(
                "INVALID_CHECKS",
                f"checks[{key!r}] 状态必须是 {list(CHECK_STATUSES)} 之一，收到 {status!r}",
                422,
                field="checks",
                key=key,
                allowed=list(CHECK_STATUSES),
            )
        out[key] = status
    return out


def _round_delta(value: float) -> float:
    rounded = round(float(value), 12)
    return 0.0 if rounded == 0 else rounded


def _round_percent(value: float) -> float:
    rounded = round(float(value), 6)
    return 0.0 if rounded == 0 else rounded


# --------------------------------------------------------------------------- #
# diff 引擎（纯函数，便于直接单测）
# --------------------------------------------------------------------------- #
def _json_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a is b
    if _is_number(a) and _is_number(b):
        return float(a) == float(b)
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
    return a == b


def _join_path(parts: list[str]) -> str:
    return ".".join(parts)


def _flatten_leaves(value: Any, parts: list[str]) -> Iterator[tuple[str, list[str], Any]]:
    if isinstance(value, dict) and value:
        for key in sorted(value):
            yield from _flatten_leaves(value[key], [*parts, key])
    else:
        yield _join_path(parts), list(parts), value


def _diff_params(va: Mapping[str, Any], vb: Mapping[str, Any]) -> dict[str, Any]:
    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []

    def walk(a: Any, b: Any, parts: list[str]) -> None:
        if isinstance(a, dict) and isinstance(b, dict):
            for key in sorted(set(a) | set(b)):
                child = [*parts, key]
                if key not in a:
                    for path, path_parts, value in _flatten_leaves(b[key], child):
                        added.append({"path": path, "path_parts": path_parts, "value": value})
                elif key not in b:
                    for path, path_parts, value in _flatten_leaves(a[key], child):
                        removed.append({"path": path, "path_parts": path_parts, "value": value})
                else:
                    walk(a[key], b[key], child)
            return
        if _json_equal(a, b):
            return
        entry: dict[str, Any] = {
            "path": _join_path(parts),
            "path_parts": list(parts),
            "from": a,
            "to": b,
        }
        if _is_number(a) and _is_number(b):
            entry["delta"] = _round_delta(float(b) - float(a))
        changed.append(entry)

    walk(dict(va), dict(vb), [])
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "total_changes": len(added) + len(removed) + len(changed),
    }


def _diff_metrics(va: Mapping[str, Any], vb: Mapping[str, Any]) -> dict[str, Any]:
    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    for key in sorted(set(va) | set(vb)):
        if key not in va:
            added.append({"key": key, "value": vb[key]})
        elif key not in vb:
            removed.append({"key": key, "value": va[key]})
        else:
            a, b = va[key], vb[key]
            if float(a) == float(b):
                continue
            delta = _round_delta(float(b) - float(a))
            entry: dict[str, Any] = {"key": key, "from": a, "to": b, "delta": delta}
            entry["delta_percent"] = (
                _round_percent((float(b) - float(a)) / abs(float(a)) * 100.0) if float(a) != 0 else None
            )
            changed.append(entry)
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "total_changes": len(added) + len(removed) + len(changed),
    }


def _diff_checks(va: Mapping[str, Any], vb: Mapping[str, Any]) -> dict[str, Any]:
    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    regressions: list[str] = []
    improvements: list[str] = []
    for name in sorted(set(va) | set(vb)):
        if name not in va:
            added.append({"name": name, "status": vb[name]})
        elif name not in vb:
            removed.append({"name": name, "status": va[name]})
        else:
            before, after = va[name], vb[name]
            if before == after:
                continue
            direction = "changed"
            if before == "pass" and after == "fail":
                direction = "regressed"
                regressions.append(name)
            elif before == "fail" and after == "pass":
                direction = "improved"
                improvements.append(name)
            changed.append(
                {
                    "name": name,
                    "from": before,
                    "to": after,
                    "transition": f"{before}→{after}",
                    "direction": direction,
                }
            )
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "regressions": regressions,
        "improvements": improvements,
        "total_changes": len(added) + len(removed) + len(changed),
    }


def _version_summary(record: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "version_id": record.get("version_id"),
        "sequence": record.get("sequence"),
        "branch": record.get("branch"),
        "parent_version_id": record.get("parent_version_id"),
        "timestamp": record.get("timestamp"),
        "author": record.get("author"),
        "message": record.get("message"),
        "rolled_back_from": record.get("rolled_back_from"),
        "content_hash": record.get("content_hash"),
    }


def build_version_diff(v_a: Mapping[str, Any], v_b: Mapping[str, Any]) -> dict[str, Any]:
    """计算两条版本快照的结构化 diff（参数 / 指标 / 检查）。"""
    params = _diff_params(v_a.get("params") or {}, v_b.get("params") or {})
    metrics = _diff_metrics(v_a.get("metrics") or {}, v_b.get("metrics") or {})
    checks = _diff_checks(v_a.get("checks") or {}, v_b.get("checks") or {})
    total = params["total_changes"] + metrics["total_changes"] + checks["total_changes"]
    return {
        "schema_version": SCHEMA_VERSION,
        "module": MODULE_NAME,
        "project_id": v_a.get("project_id"),
        "from_version_id": v_a.get("version_id"),
        "to_version_id": v_b.get("version_id"),
        "from_summary": _version_summary(v_a),
        "to_summary": _version_summary(v_b),
        "identical": total == 0,
        "params": params,
        "metrics": metrics,
        "checks": checks,
        "summary": {
            "params_changes": params["total_changes"],
            "metrics_changes": metrics["total_changes"],
            "checks_changes": checks["total_changes"],
            "total_changes": total,
            "has_regressions": bool(checks["regressions"]),
            "has_improvements": bool(checks["improvements"]),
        },
    }


def diff_versions(v_a: Mapping[str, Any], v_b: Mapping[str, Any]) -> dict[str, Any]:
    """模块级入口：直接对比两条版本快照记录（与 ``build_version_diff`` 等价）。"""
    return build_version_diff(v_a, v_b)


# --------------------------------------------------------------------------- #
# 工作台
# --------------------------------------------------------------------------- #
class ProjectWorkbench:
    """本地项目 / 版本工作台（线程安全、无内存缓存，所有状态以磁盘为准）。"""

    def __init__(
        self,
        root_dir: str | os.PathLike[str] | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        default_author: str = DEFAULT_AUTHOR,
    ):
        self.root_dir = self._resolve_root(root_dir)
        self._lock = _lock_for_root(self.root_dir)
        self._clock = clock
        self.default_author = default_author

    # ------------------------------------------------------------------ root
    @staticmethod
    def _resolve_root(root_dir: str | os.PathLike[str] | None) -> Path:
        if root_dir is not None:
            raw = os.fspath(root_dir)
        else:
            env_value = os.environ.get(ENV_PROJECTS_DIR, "").strip()
            raw = env_value if env_value else os.path.join(os.getcwd(), "data", DEFAULT_ROOT_DIRNAME)
        return Path(raw).expanduser().resolve()

    def _now(self) -> str:
        dt = self._clock() if self._clock is not None else datetime.now(timezone.utc)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")

    # ------------------------------------------------------------------ paths
    def _project_dir(self, project_id: str) -> Path:
        _validate_project_id(project_id)
        proj_dir = self.root_dir / project_id
        if proj_dir.is_symlink():
            raise WorkbenchError("PATH_NOT_ALLOWED", "项目目录是符号链接，拒绝访问", 403, project_id=project_id)
        resolved = proj_dir.resolve(strict=False)
        if resolved != self.root_dir and self.root_dir not in resolved.parents:
            raise WorkbenchError("PATH_NOT_ALLOWED", "项目路径越出工作台根目录，拒绝访问", 403)
        return proj_dir

    def _versions_dir(self, project_id: str) -> Path:
        proj_dir = self._project_dir(project_id)
        versions_dir = proj_dir / "versions"
        if versions_dir.is_symlink():
            raise WorkbenchError("PATH_NOT_ALLOWED", "versions 目录是符号链接，拒绝访问", 403, project_id=project_id)
        return versions_dir

    def _version_path(self, project_id: str, version_id: str) -> Path:
        _validate_version_id(version_id)
        versions_dir = self._versions_dir(project_id)
        path = versions_dir / f"{version_id}.json"
        if path.is_symlink():
            raise WorkbenchError(
                "PATH_NOT_ALLOWED", "版本文件是符号链接，拒绝访问", 403, project_id=project_id, version_id=version_id
            )
        resolved = path.resolve(strict=False)
        if self.root_dir not in resolved.parents:
            raise WorkbenchError("PATH_NOT_ALLOWED", "版本路径越出工作台根目录，拒绝访问", 403)
        return path

    def _version_ids_on_disk(self, project_id: str) -> list[str]:
        versions_dir = self._versions_dir(project_id)
        if not versions_dir.is_dir():
            return []
        ids: list[str] = []
        for child in versions_dir.iterdir():
            match = _VERSION_FILE_RE.match(child.name)
            if match:
                ids.append(match.group(1))
        ids.sort(key=lambda vid: int(vid[1:]))
        return ids

    # ------------------------------------------------------------------ meta io
    def _meta_path(self, project_id: str) -> Path:
        proj_dir = self._project_dir(project_id)
        meta_path = proj_dir / "project.json"
        if meta_path.is_symlink():
            raise WorkbenchError("PATH_NOT_ALLOWED", "project.json 是符号链接，拒绝访问", 403, project_id=project_id)
        return meta_path

    def _load_meta(self, project_id: str) -> dict[str, Any]:
        meta_path = self._meta_path(project_id)
        if not meta_path.is_file():
            raise WorkbenchError("PROJECT_NOT_FOUND", f"项目 {project_id!r} 不存在", 404, project_id=project_id)
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkbenchError(
                "PROJECT_CORRUPTED",
                f"项目 {project_id!r} 的 project.json 无法解析（{exc.__class__.__name__}）",
                409,
                project_id=project_id,
            )
        if (
            not isinstance(meta, dict)
            or meta.get("module") != MODULE_NAME
            or meta.get("record_type") != "project_meta"
            or meta.get("project_id") != project_id
            or not isinstance(meta.get("branches"), dict)
        ):
            raise WorkbenchError(
                "PROJECT_CORRUPTED", f"项目 {project_id!r} 的 project.json 结构不合法", 409, project_id=project_id
            )
        return meta

    def _save_meta(self, meta: dict[str, Any]) -> None:
        meta_path = self._meta_path(str(meta["project_id"]))
        _atomic_write_json(meta_path, meta)

    @staticmethod
    def _require_active(meta: Mapping[str, Any]) -> None:
        if meta.get("archived"):
            raise WorkbenchError(
                "PROJECT_ARCHIVED",
                "项目已归档（软删），不能写入；请先调用恢复（restore）",
                409,
                project_id=meta.get("project_id"),
                archived=True,
            )

    def _branch_entry(self, meta: Mapping[str, Any], branch: str) -> dict[str, Any]:
        _validate_branch_name(branch)
        branches = meta["branches"]
        info = branches.get(branch)
        if not isinstance(info, dict):
            raise WorkbenchError(
                "BRANCH_NOT_FOUND",
                f"分支 {branch!r} 不存在",
                404,
                project_id=meta.get("project_id"),
                branch=branch,
            )
        return info

    # ------------------------------------------------------------------ views
    def _project_view(self, meta: Mapping[str, Any]) -> dict[str, Any]:
        pid = str(meta["project_id"])
        ids = self._version_ids_on_disk(pid)
        default_branch = meta.get("default_branch", DEFAULT_BRANCH)
        branches: list[dict[str, Any]] = []
        for name in sorted(meta["branches"], key=lambda n: (n != default_branch, n)):
            b = meta["branches"][name]
            branches.append(
                {
                    "name": name,
                    "is_default": name == default_branch,
                    "head_version_id": b.get("head_version_id"),
                    "created_at": b.get("created_at"),
                    "created_from_version_id": b.get("created_from_version_id"),
                    "note": b.get("note", ""),
                }
            )
        return {
            "project_id": pid,
            "name": meta.get("name"),
            "description": meta.get("description", ""),
            "created_at": meta.get("created_at"),
            "updated_at": meta.get("updated_at"),
            "archived": bool(meta.get("archived", False)),
            "archived_at": meta.get("archived_at"),
            "default_branch": default_branch,
            "branch_count": len(branches),
            "version_count": len(ids),
            "branches": branches,
        }

    def _branch_view(
        self,
        meta: Mapping[str, Any],
        branch: str,
        records: Mapping[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        pid = str(meta["project_id"])
        b = meta["branches"][branch]
        head_id = b.get("head_version_id")
        if records is None:
            records = {vid: self._load_version(pid, vid) for vid in self._version_ids_on_disk(pid)}
        head_record = records.get(head_id) if head_id is not None else None
        if head_id is not None and head_record is None:
            raise WorkbenchError(
                "PROJECT_CORRUPTED",
                f"分支 {branch!r} 的头版本 {head_id!r} 在磁盘上不存在",
                409,
                project_id=pid,
                branch=branch,
                head_version_id=head_id,
            )
        return {
            "name": branch,
            "is_default": branch == meta.get("default_branch", DEFAULT_BRANCH),
            "head_version_id": head_id,
            "created_at": b.get("created_at"),
            "created_from_version_id": b.get("created_from_version_id"),
            "note": b.get("note", ""),
            "commit_count": sum(1 for rec in records.values() if rec.get("branch") == branch),
            "head": _version_summary(head_record) if head_record is not None else None,
        }

    # ------------------------------------------------------------------ projects
    def create_project(
        self,
        name: str,
        *,
        project_id: str | None = None,
        description: str = "",
    ) -> dict[str, Any]:
        clean_name = _validate_text(name, "name", "INVALID_NAME", MAX_PROJECT_NAME_LEN)
        clean_description = _validate_text(
            "" if description is None else description,
            "description",
            "INVALID_DESCRIPTION",
            MAX_DESCRIPTION_LEN,
            allow_empty=True,
            multiline=True,
        )
        pid = f"prj_{uuid.uuid4().hex[:12]}" if project_id is None else _validate_project_id(project_id)
        with self._lock:
            self.root_dir.mkdir(parents=True, exist_ok=True)
            proj_dir = self._project_dir(pid)
            if proj_dir.exists() or proj_dir.is_symlink():
                raise WorkbenchError("PROJECT_EXISTS", f"项目 {pid!r} 已存在", 409, project_id=pid)
            now = self._now()
            meta: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "module": MODULE_NAME,
                "record_type": "project_meta",
                "project_id": pid,
                "name": clean_name,
                "description": clean_description,
                "created_at": now,
                "updated_at": now,
                "archived": False,
                "archived_at": None,
                "default_branch": DEFAULT_BRANCH,
                "branches": {
                    DEFAULT_BRANCH: {
                        "name": DEFAULT_BRANCH,
                        "head_version_id": None,
                        "created_at": now,
                        "created_from_version_id": None,
                        "note": "",
                    }
                },
            }
            (proj_dir / "versions").mkdir(parents=True, exist_ok=False)
            try:
                _atomic_write_json(proj_dir / "project.json", meta)
            except BaseException:
                # 不留下半成品：只回收本次刚创建的空目录（rmdir 仅在空目录时成功）
                try:
                    (proj_dir / "versions").rmdir()
                    proj_dir.rmdir()
                except OSError:
                    pass
                raise
            return self._project_view(meta)

    def list_projects(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            if not self.root_dir.is_dir():
                return []
            out: list[dict[str, Any]] = []
            for child in sorted(self.root_dir.iterdir(), key=lambda p: p.name):
                if child.is_symlink() or not child.is_dir():
                    continue
                if not _PROJECT_ID_RE.match(child.name):
                    continue
                meta_path = child / "project.json"
                if meta_path.is_symlink():
                    raise WorkbenchError(
                        "PATH_NOT_ALLOWED", "project.json 是符号链接，拒绝访问", 403, project_id=child.name
                    )
                if not meta_path.is_file():
                    continue
                meta = self._load_meta(child.name)
                if meta.get("archived") and not include_archived:
                    continue
                out.append(self._project_view(meta))
            out.sort(key=lambda p: (p.get("updated_at") or "", p["project_id"]), reverse=True)
            return out

    def get_project(self, project_id: str) -> dict[str, Any]:
        with self._lock:
            meta = self._load_meta(_validate_project_id(project_id))
            return self._project_view(meta)

    def update_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        if name is None and description is None:
            raise WorkbenchError("INVALID_REQUEST", "至少提供 name 或 description 之一", 422)
        clean_name = None if name is None else _validate_text(name, "name", "INVALID_NAME", MAX_PROJECT_NAME_LEN)
        clean_description = (
            None
            if description is None
            else _validate_text(
                description, "description", "INVALID_DESCRIPTION", MAX_DESCRIPTION_LEN, allow_empty=True, multiline=True
            )
        )
        with self._lock:
            meta = self._load_meta(_validate_project_id(project_id))
            self._require_active(meta)
            if clean_name is not None:
                meta["name"] = clean_name
            if clean_description is not None:
                meta["description"] = clean_description
            meta["updated_at"] = self._now()
            self._save_meta(meta)
            return self._project_view(meta)

    def rename_project(self, project_id: str, new_name: str) -> dict[str, Any]:
        return self.update_project(project_id, name=new_name)

    def archive_project(self, project_id: str) -> dict[str, Any]:
        with self._lock:
            meta = self._load_meta(_validate_project_id(project_id))
            if not meta.get("archived"):
                now = self._now()
                meta["archived"] = True
                meta["archived_at"] = now
                meta["updated_at"] = now
                self._save_meta(meta)
            return self._project_view(meta)

    def delete_project(self, project_id: str) -> dict[str, Any]:
        """软删：仅归档，不删除任何文件（本模块不提供硬删除）。"""
        return self.archive_project(project_id)

    def restore_project(self, project_id: str) -> dict[str, Any]:
        with self._lock:
            meta = self._load_meta(_validate_project_id(project_id))
            if meta.get("archived"):
                meta["archived"] = False
                meta["archived_at"] = None
                meta["updated_at"] = self._now()
                self._save_meta(meta)
            return self._project_view(meta)

    # ------------------------------------------------------------------ versions
    def _next_sequence(self, project_id: str) -> int:
        ids = self._version_ids_on_disk(project_id)
        return max((int(vid[1:]) for vid in ids), default=0) + 1

    def _assert_versions_dir_has_no_symlinks(self, project_id: str) -> None:
        """写前 fail-closed：versions 目录中任何形如 vN.json 的符号链接都拒绝写入。"""
        versions_dir = self._versions_dir(project_id)
        if not versions_dir.is_dir():
            return
        for child in versions_dir.iterdir():
            if _VERSION_FILE_RE.match(child.name) and child.is_symlink():
                raise WorkbenchError(
                    "PATH_NOT_ALLOWED",
                    "versions 目录中存在符号链接版本文件，拒绝写入",
                    403,
                    project_id=project_id,
                    file=child.name,
                )

    def _load_version(self, project_id: str, version_id: str) -> dict[str, Any]:
        version_id = _validate_version_id(version_id)
        path = self._version_path(project_id, version_id)
        if not path.is_file():
            raise WorkbenchError(
                "VERSION_NOT_FOUND",
                f"版本 {version_id!r} 不存在",
                404,
                project_id=project_id,
                version_id=version_id,
            )
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise WorkbenchError(
                "VERSION_CORRUPTED",
                f"版本 {version_id!r} 无法读取（{exc.__class__.__name__}）",
                409,
                project_id=project_id,
                version_id=version_id,
            )
        try:
            record = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            raise WorkbenchError(
                "VERSION_CORRUPTED",
                f"版本 {version_id!r} 的 JSON 解析失败：文件已损坏或被篡改",
                409,
                project_id=project_id,
                version_id=version_id,
            )
        if not isinstance(record, dict):
            raise WorkbenchError(
                "VERSION_CORRUPTED",
                f"版本 {version_id!r} 的快照不是 JSON 对象",
                409,
                project_id=project_id,
                version_id=version_id,
            )
        stored_hash = record.get("content_hash")
        if not isinstance(stored_hash, str) or len(stored_hash) != 64:
            raise WorkbenchError(
                "VERSION_CORRUPTED",
                f"版本 {version_id!r} 缺少合法的 content_hash（SHA-256）",
                409,
                project_id=project_id,
                version_id=version_id,
            )
        if record.get("version_id") != version_id or record.get("project_id") != project_id:
            raise WorkbenchError(
                "VERSION_CORRUPTED",
                f"版本 {version_id!r} 的元数据与文件路径不一致",
                409,
                project_id=project_id,
                version_id=version_id,
            )
        try:
            expected_hash = compute_version_hash(record)
        except (TypeError, ValueError):
            raise WorkbenchError(
                "VERSION_CORRUPTED",
                f"版本 {version_id!r} 含不可哈希化的值，文件已损坏",
                409,
                project_id=project_id,
                version_id=version_id,
            )
        if not hmac.compare_digest(stored_hash, expected_hash):
            raise WorkbenchError(
                "VERSION_CORRUPTED",
                f"版本 {version_id!r} 的 content_hash 校验失败：文件内容已被改动或损坏",
                409,
                project_id=project_id,
                version_id=version_id,
                stored_hash=stored_hash,
                expected_hash=expected_hash,
            )
        seq = record.get("sequence")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1 or version_id != f"v{seq}":
            raise WorkbenchError(
                "VERSION_CORRUPTED",
                f"版本 {version_id!r} 的 sequence 与版本号不一致",
                409,
                project_id=project_id,
                version_id=version_id,
            )
        if (
            not isinstance(record.get("params"), dict)
            or not isinstance(record.get("metrics"), dict)
            or not isinstance(record.get("checks"), dict)
        ):
            raise WorkbenchError(
                "VERSION_CORRUPTED",
                f"版本 {version_id!r} 的 params / metrics / checks 结构不合法",
                409,
                project_id=project_id,
                version_id=version_id,
            )
        return record

    def commit_version(
        self,
        project_id: str,
        *,
        params: Mapping[str, Any],
        branch: str = DEFAULT_BRANCH,
        message: str = "",
        author: str | None = None,
        metrics: Mapping[str, Any] | None = None,
        checks: Mapping[str, Any] | None = None,
        expected_parent_version_id: str | None = None,
    ) -> dict[str, Any]:
        project_id = _validate_project_id(project_id)
        branch = _validate_branch_name(branch)
        clean_params = _validate_params(params)
        clean_metrics = _validate_metrics(metrics)
        clean_checks = _validate_checks(checks)
        clean_message = _validate_text(
            "" if message is None else message,
            "message",
            "INVALID_MESSAGE",
            MAX_MESSAGE_LEN,
            allow_empty=True,
            multiline=True,
        )
        clean_author = _validate_text(
            self.default_author if author is None else author, "author", "INVALID_AUTHOR", MAX_AUTHOR_LEN
        )
        if expected_parent_version_id is not None:
            expected_parent_version_id = _validate_version_id(expected_parent_version_id)
        with self._lock:
            meta = self._load_meta(project_id)
            self._require_active(meta)
            binfo = self._branch_entry(meta, branch)
            head = binfo.get("head_version_id")
            if expected_parent_version_id is not None and expected_parent_version_id != head:
                raise WorkbenchError(
                    "HEAD_CONFLICT",
                    f"分支 {branch!r} 当前头版本是 {head!r}，与 expected_parent_version_id={expected_parent_version_id!r} 不一致",
                    409,
                    project_id=project_id,
                    branch=branch,
                    expected_parent_version_id=expected_parent_version_id,
                    actual_head_version_id=head,
                )
            if head is not None:
                self._load_version(project_id, head)
            self._assert_versions_dir_has_no_symlinks(project_id)
            sequence = self._next_sequence(project_id)
            version_id = f"v{sequence}"
            now = self._now()
            record: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "module": MODULE_NAME,
                "record_type": "version_snapshot",
                "project_id": project_id,
                "version_id": version_id,
                "sequence": sequence,
                "branch": branch,
                "parent_version_id": head,
                "timestamp": now,
                "author": clean_author,
                "message": clean_message,
                "params": clean_params,
                "metrics": clean_metrics,
                "checks": clean_checks,
                "rolled_back_from": None,
            }
            record["content_hash"] = compute_version_hash(record)
            path = self._version_path(project_id, version_id)
            if path.exists() or path.is_symlink():
                raise WorkbenchError(
                    "VERSION_EXISTS",
                    f"版本 {version_id!r} 已存在，拒绝覆盖",
                    409,
                    project_id=project_id,
                    version_id=version_id,
                )
            self._versions_dir(project_id).mkdir(parents=True, exist_ok=True)
            _atomic_write_json(path, record)
            binfo["head_version_id"] = version_id
            meta["updated_at"] = now
            try:
                self._save_meta(meta)
            except BaseException:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            return record

    def get_version(self, project_id: str, version_id: str) -> dict[str, Any]:
        with self._lock:
            self._load_meta(_validate_project_id(project_id))
            return self._load_version(project_id, version_id)

    def list_versions(self, project_id: str, *, branch: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            meta = self._load_meta(_validate_project_id(project_id))
            pid = str(meta["project_id"])
            if branch is not None:
                branch = _validate_branch_name(branch)
                binfo = self._branch_entry(meta, branch)
                head = binfo.get("head_version_id")
                if head is None:
                    return []
                chain: list[dict[str, Any]] = []
                seen: set[str] = set()
                current: str | None = head
                while current is not None:
                    if current in seen:
                        raise WorkbenchError(
                            "PROJECT_CORRUPTED",
                            f"分支 {branch!r} 的版本父链出现环",
                            409,
                            project_id=pid,
                            branch=branch,
                        )
                    seen.add(current)
                    record = self._load_version(pid, current)
                    chain.append(record)
                    current = record.get("parent_version_id")
                chain.sort(key=lambda rec: int(rec["sequence"]))
                return chain
            return [self._load_version(pid, vid) for vid in self._version_ids_on_disk(pid)]

    # ------------------------------------------------------------------ branches
    def create_branch(
        self,
        project_id: str,
        name: str,
        *,
        from_version_id: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        project_id = _validate_project_id(project_id)
        branch_name = _validate_branch_name(name)
        clean_note = _validate_text(
            "" if note is None else note, "note", "INVALID_NOTE", MAX_NOTE_LEN, allow_empty=True
        )
        if from_version_id is not None:
            from_version_id = _validate_version_id(from_version_id)
        with self._lock:
            meta = self._load_meta(project_id)
            self._require_active(meta)
            if branch_name in meta["branches"]:
                raise WorkbenchError(
                    "BRANCH_EXISTS",
                    f"分支 {branch_name!r} 已存在",
                    409,
                    project_id=project_id,
                    branch=branch_name,
                )
            if from_version_id is None:
                default_branch = meta.get("default_branch", DEFAULT_BRANCH)
                default_info = meta["branches"].get(default_branch) or {}
                from_version_id = default_info.get("head_version_id")
                if from_version_id is None:
                    raise WorkbenchError(
                        "NO_VERSIONS_YET",
                        "默认分支还没有任何版本，无法切新分支；请先提交一个版本或显式指定 from_version_id",
                        422,
                        project_id=project_id,
                    )
            self._load_version(project_id, from_version_id)  # 校验目标版本存在且哈希完整
            now = self._now()
            binfo = {
                "name": branch_name,
                "head_version_id": from_version_id,
                "created_at": now,
                "created_from_version_id": from_version_id,
                "note": clean_note,
            }
            meta["branches"][branch_name] = binfo
            meta["updated_at"] = now
            self._save_meta(meta)
            return self._branch_view(meta, branch_name)

    def list_branches(self, project_id: str) -> list[dict[str, Any]]:
        with self._lock:
            meta = self._load_meta(_validate_project_id(project_id))
            pid = str(meta["project_id"])
            records = {vid: self._load_version(pid, vid) for vid in self._version_ids_on_disk(pid)}
            default_branch = meta.get("default_branch", DEFAULT_BRANCH)
            names = sorted(meta["branches"], key=lambda n: (n != default_branch, n))
            return [self._branch_view(meta, name, records) for name in names]

    # ------------------------------------------------------------------ diff / rollback
    def diff_versions(self, project_id: str, from_version_id: str, to_version_id: str) -> dict[str, Any]:
        with self._lock:
            self._load_meta(_validate_project_id(project_id))
            v_a = self._load_version(project_id, from_version_id)
            v_b = self._load_version(project_id, to_version_id)
            return build_version_diff(v_a, v_b)

    def rollback_to(
        self,
        project_id: str,
        branch: str,
        target_version_id: str,
        *,
        author: str | None = None,
        message: str | None = None,
    ) -> dict[str, Any]:
        project_id = _validate_project_id(project_id)
        branch = _validate_branch_name(branch)
        target = _validate_version_id(target_version_id)
        clean_author = _validate_text(
            self.default_author if author is None else author, "author", "INVALID_AUTHOR", MAX_AUTHOR_LEN
        )
        clean_message = (
            None
            if message is None
            else _validate_text(message, "message", "INVALID_MESSAGE", MAX_MESSAGE_LEN, allow_empty=True, multiline=True)
        )
        with self._lock:
            meta = self._load_meta(project_id)
            self._require_active(meta)
            binfo = self._branch_entry(meta, branch)
            head = binfo.get("head_version_id")
            target_record = self._load_version(project_id, target)
            if head == target:
                raise WorkbenchError(
                    "ALREADY_AT_TARGET",
                    f"分支 {branch!r} 的头版本已经是 {target!r}，无需回退",
                    409,
                    project_id=project_id,
                    branch=branch,
                    current_head_version_id=head,
                )
            if head is not None:
                self._load_version(project_id, head)
            self._assert_versions_dir_has_no_symlinks(project_id)
            sequence = self._next_sequence(project_id)
            version_id = f"v{sequence}"
            now = self._now()
            record: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "module": MODULE_NAME,
                "record_type": "version_snapshot",
                "project_id": project_id,
                "version_id": version_id,
                "sequence": sequence,
                "branch": branch,
                "parent_version_id": head,
                "timestamp": now,
                "author": clean_author,
                "message": clean_message if clean_message is not None else f"rollback to {target}",
                "params": copy.deepcopy(target_record["params"]),
                "metrics": copy.deepcopy(target_record["metrics"]),
                "checks": copy.deepcopy(target_record["checks"]),
                "rolled_back_from": target,
            }
            record["content_hash"] = compute_version_hash(record)
            path = self._version_path(project_id, version_id)
            if path.exists() or path.is_symlink():
                raise WorkbenchError(
                    "VERSION_EXISTS",
                    f"版本 {version_id!r} 已存在，拒绝覆盖",
                    409,
                    project_id=project_id,
                    version_id=version_id,
                )
            self._versions_dir(project_id).mkdir(parents=True, exist_ok=True)
            _atomic_write_json(path, record)
            binfo["head_version_id"] = version_id
            meta["updated_at"] = now
            try:
                self._save_meta(meta)
            except BaseException:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            return {
                "version": record,
                "target_version_id": target,
                "previous_head_version_id": head,
                "history_preserved": True,
            }

    # ------------------------------------------------------------------ integrity
    def verify_integrity(self, project_id: str) -> dict[str, Any]:
        """逐版本重算 SHA-256，并检查父链引用与分支头指针。"""
        with self._lock:
            meta = self._load_meta(_validate_project_id(project_id))
            pid = str(meta["project_id"])
            ids = self._version_ids_on_disk(pid)
            id_set = set(ids)
            corrupted: list[dict[str, Any]] = []
            valid = 0
            for vid in ids:
                try:
                    record = self._load_version(pid, vid)
                except WorkbenchError as exc:
                    corrupted.append({"version_id": vid, "code": exc.code, "message": exc.message})
                    continue
                valid += 1
                parent = record.get("parent_version_id")
                if parent is not None and parent not in id_set:
                    corrupted.append(
                        {
                            "version_id": vid,
                            "code": "PARENT_MISSING",
                            "message": f"父版本 {parent!r} 不存在",
                            "parent_version_id": parent,
                        }
                    )
            for branch_name, binfo in sorted(meta["branches"].items()):
                head = binfo.get("head_version_id")
                if head is not None and head not in id_set:
                    corrupted.append(
                        {
                            "branch": branch_name,
                            "code": "HEAD_MISSING",
                            "message": f"分支 {branch_name!r} 的头版本 {head!r} 不存在",
                            "head_version_id": head,
                        }
                    )
            return {
                "ok": not corrupted,
                "project_id": pid,
                "checked_versions": len(ids),
                "valid_versions": valid,
                "branch_count": len(meta["branches"]),
                "corrupted": corrupted,
            }


# --------------------------------------------------------------------------- #
# 原子写
# --------------------------------------------------------------------------- #
def _atomic_write_json(path: Path, data: Any) -> None:
    """同目录临时文件 + fsync + ``os.replace``；失败时清理临时文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


__all__ = [
    "SCHEMA_VERSION",
    "MODULE_NAME",
    "ENV_PROJECTS_DIR",
    "DEFAULT_ROOT_DIRNAME",
    "DEFAULT_BRANCH",
    "DEFAULT_AUTHOR",
    "CHECK_STATUSES",
    "MAX_PARAMS_BYTES",
    "MAX_JSON_DEPTH",
    "WorkbenchError",
    "ProjectWorkbench",
    "compute_version_hash",
    "build_version_diff",
    "diff_versions",
]
