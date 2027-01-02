"""Phase 2 收口：多方案版本工作区（``VariantWorkspace`` / ``VariantManager``）。

每个工作区是一条「零件族 + 结构方案」的参数版本栈：

  * 每个版本快照记录：``version_id``、``timestamp``、``parent_version_id``、``params``、
    ``edit_summary``、``status``、``measurement``、``step_path``、``stl_path``、
    ``advisor_report``、``build_error``（以及 ``requested_edits`` / ``scoring``）。
  * **每次构建都真走 build123d 沙箱**（``Build123dAdapter.build``）导出
    ``part.step`` + ``part.stl``，再用真实 B-rep/trimesh 测量与工程顾问 ``analyze()``
    出报告，最后用 ``score_advisor_report`` 出透明打分表。
  * **改参**：支持自然语言（``text``）或结构化（``edits``）指令；解析失败 / 参数校验
    不通过 / 沙箱构建失败都会保留一条 ``status="failed"`` 的失败版本记录（带
    ``build_error``），当前生效版本指针不动，**绝不删除旧版本模型文件**。
  * **回退**：``rollback()`` 一键回到上一通过版本（或指定通过版本），只移动
    ``current_version_id`` 指针并写 ``rollback_log``；所有历史版本与 STEP/STL 完整保留。
  * 工作区状态持久化到 ``<root>/<workspace_id>/workspace.json``，模型文件在
    ``<root>/<workspace_id>/versions/<version_id>/part.{step,stl}``。
"""

from __future__ import annotations

import copy
import json
import math
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ais.engineering.advisor import PROCESS_IDS, analyze
from ais.engineering.materials import get_material
from ais.engineering.variants import (
    FAMILIES,
    GOAL_IDS,
    GOAL_LABELS,
    SCORING_RUBRIC,
    WEIGHT_PROFILES,
    ParamEditError,
    allowed_params,
    default_params,
    make_part_spec,
    parse_param_edit,
    score_advisor_report,
    validate_params,
    variant_ids,
    variant_script,
)
from ais.engines.build123d_adapter import Build123dAdapter

_WORKSPACE_ID_RE = re.compile(r"^vw_[a-f0-9]{12}$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class VariantError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 422, **extra: Any):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = int(status_code)
        self.extra = extra

    def to_error(self) -> dict[str, Any]:
        body: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.extra:
            body.update(self.extra)
        return body


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _round_list(vals: Any, nd: int = 4) -> Any:
    if isinstance(vals, (list, tuple)):
        return [round(float(x), nd) if _is_num(x) else x for x in vals]
    return vals


class VariantWorkspace:
    """One version stack for a (family, variant_id) design. Use ``VariantManager`` to create."""

    def __init__(
        self,
        root_dir: str | Path,
        data: dict[str, Any],
        *,
        sandbox_config: Any | None = None,
        adapter: Any | None = None,
    ):
        self.root_dir = Path(root_dir)
        self.data = data
        self.sandbox_config = sandbox_config
        self.adapter = adapter  # injection hook for tests (default: real Build123dAdapter)

    # ------------------------------------------------------------------ paths
    @property
    def workspace_id(self) -> str:
        return str(self.data["workspace_id"])

    @property
    def family(self) -> str:
        return str(self.data["family"])

    @property
    def variant_id(self) -> str:
        return str(self.data["variant_id"])

    @property
    def ws_dir(self) -> Path:
        return self.root_dir / self.workspace_id

    def version_dir(self, version_id: str) -> Path:
        return self.ws_dir / "versions" / version_id

    # ------------------------------------------------------------------ state
    @property
    def versions(self) -> list[dict[str, Any]]:
        return self.data["versions"]

    @property
    def current_version_id(self) -> str | None:
        return self.data.get("current_version_id")

    def current_version(self) -> dict[str, Any]:
        cid = self.current_version_id
        for rec in self.versions:
            if rec["version_id"] == cid:
                return rec
        # no passing version yet -> latest record (failed)
        return self.versions[-1]

    def _public(self, rec: Mapping[str, Any]) -> dict[str, Any]:
        out = copy.deepcopy(dict(rec))
        out["active"] = rec["version_id"] == self.current_version_id
        return out

    def _persist(self) -> None:
        self.ws_dir.mkdir(parents=True, exist_ok=True)
        self.data["updated_at"] = _now_iso()
        path = self.ws_dir / "workspace.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    @classmethod
    def _new_data(cls, workspace_id: str, *, family: str, variant_id: str, goal: str, material_id: str, process: str) -> dict[str, Any]:
        now = _now_iso()
        return {
            "schema_version": "1.0",
            "module": "variant_workspace",
            "workspace_id": workspace_id,
            "family": family,
            "variant_id": variant_id,
            "goal": goal,
            "material_id": material_id,
            "process": process,
            "created_at": now,
            "updated_at": now,
            "current_version_id": None,
            "versions": [],
            "rollback_log": [],
        }

    # ------------------------------------------------------------------ build
    def _next_seq(self) -> int:
        return max((int(r.get("sequence", 0)) for r in self.versions), default=0) + 1

    def _adapter(self) -> Any:
        if self.adapter is not None:
            return self.adapter
        return Build123dAdapter(self.sandbox_config)

    def _append_failed_validation(
        self,
        *,
        attempted_params: dict[str, Any],
        parent_version_id: str | None,
        edit_summary: str,
        requested_edits: dict[str, Any] | None,
        build_error: dict[str, Any],
        goal: str,
        material_id: str,
        process: str,
    ) -> dict[str, Any]:
        seq = self._next_seq()
        vid = f"v{seq}"
        try:
            part_spec = make_part_spec(self.family, attempted_params)
        except Exception:
            part_spec = None
        rec = {
            "version_id": vid,
            "sequence": seq,
            "parent_version_id": parent_version_id,
            "timestamp": _now_iso(),
            "edit_summary": edit_summary,
            "requested_edits": copy.deepcopy(requested_edits) if requested_edits is not None else None,
            "status": "failed",
            "params": {k: (float(v) if _is_num(v) else v) for k, v in attempted_params.items()},
            "part_spec": part_spec,
            "goal": goal,
            "material_id": material_id,
            "process": process,
            "measurement": None,
            "step_path": None,
            "stl_path": None,
            "advisor_report": None,
            "scoring": None,
            "build_error": copy.deepcopy(build_error),
        }
        self.versions.append(rec)
        self._persist()
        return rec

    def _build_new_version(
        self,
        *,
        params: dict[str, float],
        parent_version_id: str | None,
        edit_summary: str,
        requested_edits: dict[str, Any] | None,
        goal: str,
        material_id: str,
        process: str,
    ) -> dict[str, Any]:
        seq = self._next_seq()
        vid = f"v{seq}"
        vdir = self.version_dir(vid)
        vdir.mkdir(parents=True, exist_ok=True)
        script = variant_script(self.family, self.variant_id)
        adapter = self._adapter()
        try:
            build = adapter.build(script, params, str(vdir))
        except Exception as exc:  # pragma: no cover - defensive
            return self._append_failed_validation(
                attempted_params=params,
                parent_version_id=parent_version_id,
                edit_summary=edit_summary,
                requested_edits=requested_edits,
                build_error={"code": "BUILD_EXCEPTION", "message": f"{type(exc).__name__}: {exc}"},
                goal=goal,
                material_id=material_id,
                process=process,
            )

        step_ok = bool(build.step_path and Path(build.step_path).is_file() and Path(build.step_path).stat().st_size > 0)
        stl_ok = bool(build.stl_path and Path(build.stl_path).is_file() and Path(build.stl_path).stat().st_size > 0)
        if not build.ok or not step_ok or not stl_ok:
            return self._append_failed_validation(
                attempted_params=params,
                parent_version_id=parent_version_id,
                edit_summary=edit_summary,
                requested_edits=requested_edits,
                build_error={
                    "code": build.error_code or "BUILD_FAILED",
                    "message": build.message or "sandbox build failed",
                    "traceback_excerpt": build.traceback_excerpt or "",
                    "duration_s": float(getattr(build, "duration_s", 0.0) or 0.0),
                },
                goal=goal,
                material_id=material_id,
                process=process,
            )

        step_path = str(Path(build.step_path).resolve())
        stl_path = str(Path(build.stl_path).resolve())
        part_spec = make_part_spec(self.family, params)
        analysis_opts = self.data.get("analysis_options") if isinstance(self.data.get("analysis_options"), Mapping) else {}
        try:
            measurement = adapter.measure(step_path).to_dict()
            report = analyze(
                step_path=step_path,
                stl_path=stl_path,
                material_id=material_id,
                process=process,
                part_spec=part_spec,
                sandbox_config=self.sandbox_config,
                include_estimates=bool(analysis_opts.get("include_estimates", False)),
                cost_quantity=int(analysis_opts.get("cost_quantity", 1) or 1),
                load_case=analysis_opts.get("load_case"),
                mating_parts=analysis_opts.get("mating_parts"),
            )
            scoring = score_advisor_report(report, goal=goal, family=self.family, params=params)
        except Exception as exc:
            return self._append_failed_validation(
                attempted_params=params,
                parent_version_id=parent_version_id,
                edit_summary=edit_summary,
                requested_edits=requested_edits,
                build_error={"code": "MEASURE_OR_ADVISOR_FAILED", "message": f"{type(exc).__name__}: {exc}"},
                goal=goal,
                material_id=material_id,
                process=process,
            )

        geom = report.get("geometry") or {}
        passed = bool(
            geom.get("status") == "ok"
            and geom.get("watertight") is True
            and geom.get("shape_valid") is True
            and measurement.get("solid_count", 0) >= 1
        )
        build_error = None
        if not passed:
            build_error = {
                "code": "GEOMETRY_INVALID",
                "message": "STL/STEP 几何未通过水密/有效性检查（status=failed，未设为生效版本）",
                "watertight": geom.get("watertight"),
                "shape_valid": geom.get("shape_valid"),
            }
        rec = {
            "version_id": vid,
            "sequence": seq,
            "parent_version_id": parent_version_id,
            "timestamp": _now_iso(),
            "edit_summary": edit_summary,
            "requested_edits": copy.deepcopy(requested_edits) if requested_edits is not None else None,
            "status": "passed" if passed else "failed",
            "params": {k: float(v) for k, v in params.items()},
            "part_spec": part_spec,
            "goal": goal,
            "material_id": material_id,
            "process": process,
            "measurement": measurement,
            "step_path": step_path,
            "stl_path": stl_path,
            "advisor_report": report,
            "scoring": scoring,
            "build_error": build_error,
            "build_meta": {"duration_s": float(getattr(build, "duration_s", 0.0) or 0.0), "model_volume": build.model_volume},
        }
        self.versions.append(rec)
        if passed:
            self.data["current_version_id"] = vid
            self.data["goal"] = goal
            self.data["material_id"] = material_id
            self.data["process"] = process
        self._persist()
        return rec

    # ------------------------------------------------------------- public API
    def edit(
        self,
        *,
        text: str | None = None,
        edits: Mapping[str, Any] | None = None,
        edit_summary: str | None = None,
        goal: str | None = None,
        material_id: str | None = None,
        process: str | None = None,
    ) -> dict[str, Any]:
        """Apply a natural-language or structured parameter edit; record success or failure."""
        if (text is None) == (edits is None):
            raise VariantError("INVALID_REQUEST", "必须且只能提供 text（自然语言指令）或 edits（结构化 {参数: 数值}）之一", 422)

        active = self.current_version()
        active_passed = active.get("status") == "passed"
        base_params = dict(active.get("params") or default_params(self.family, self.variant_id))
        new_goal = goal if goal is not None else str(self.data.get("goal") or "balanced")
        new_material = material_id if material_id is not None else str(self.data.get("material_id") or "aluminum_6061_t6")
        new_process = process if process is not None else str(self.data.get("process") or "auto")
        if new_goal not in WEIGHT_PROFILES:
            raise VariantError("UNKNOWN_GOAL", f"unknown goal {new_goal!r}; allowed: {list(GOAL_IDS)}", 422)
        if new_material is not None and get_material(new_material) is None:
            raise VariantError("UNKNOWN_MATERIAL", f"unknown material_id {new_material!r}", 422)
        if str(new_process) not in PROCESS_IDS:
            raise VariantError("INVALID_PROCESS", f"invalid process {new_process!r}; allowed: {list(PROCESS_IDS)}", 422)

        parent_id = active.get("version_id") if active_passed else None
        summary = edit_summary or (
            f"text: {text.strip()}" if isinstance(text, str) else f"edits: {dict(edits or {})}"
        )
        allowed = allowed_params(self.family, self.variant_id)
        requested: dict[str, float] | None = None
        build_error: dict[str, Any] | None = None
        attempted = dict(base_params)

        if text is not None:
            try:
                requested = parse_param_edit(text, family=self.family, variant_id=self.variant_id)
            except ParamEditError as exc:
                build_error = exc.to_error()
        else:
            raw = edits
            if not isinstance(raw, Mapping) or len(raw) == 0:
                build_error = {
                    "code": "INVALID_PARAMETER_EDIT",
                    "message": "edits 必须是非空对象 {参数名: 数值}",
                    "supported_params": sorted(allowed),
                }
            else:
                unknown = sorted(k for k in raw.keys() if k not in allowed)
                bad_vals = sorted(k for k, v in raw.items() if k in allowed and not _is_num(v))
                if unknown:
                    build_error = {
                        "code": "UNKNOWN_PARAMETER",
                        "message": f"未知/不适用于方案 {self.variant_id} 的参数：{unknown}；可用参数：{sorted(allowed)}",
                        "unknown_parameters": unknown,
                        "supported_params": sorted(allowed),
                    }
                elif bad_vals:
                    build_error = {
                        "code": "INVALID_PARAMETER_VALUE",
                        "message": f"参数值必须为有限数值：{bad_vals}",
                        "invalid_parameters": bad_vals,
                    }
                else:
                    requested = {k: float(v) for k, v in raw.items()}

        if requested is not None:
            attempted = dict(base_params)
            attempted.update(requested)
            errors = validate_params(self.family, self.variant_id, attempted)
            if errors:
                build_error = {
                    "code": "PARAM_VALIDATION_FAILED",
                    "message": "参数校验未通过，未构建模型：" + "；".join(errors),
                    "errors": errors,
                    "requested_edits": requested,
                }
        elif build_error is not None:
            attempted = base_params

        if build_error is not None:
            attempted_out = {k: (float(v) if _is_num(v) else v) for k, v in attempted.items()}
            rec = self._append_failed_validation(
                attempted_params=attempted_out,
                parent_version_id=active.get("version_id"),
                edit_summary=summary,
                requested_edits=requested,
                build_error=build_error,
                goal=new_goal,
                material_id=new_material,
                process=str(new_process),
            )
            return {
                "ok": False,
                "workspace_id": self.workspace_id,
                "error": copy.deepcopy(build_error),
                "new_version": self._public(rec),
                "active_version_id": self.current_version_id,
                "active_version": self._public(self.current_version()),
                "message": f"改参失败已记录为 {rec['version_id']}（status=failed）；生效版本仍为 {self.current_version_id}，旧模型文件未删除",
            }

        assert requested is not None
        rec = self._build_new_version(
            params=attempted,
            parent_version_id=active.get("version_id"),
            edit_summary=summary,
            requested_edits=requested,
            goal=new_goal,
            material_id=new_material,
            process=str(new_process),
        )
        ok = rec["status"] == "passed"
        out: dict[str, Any] = {
            "ok": ok,
            "workspace_id": self.workspace_id,
            "applied_edits": requested,
            "new_version": self._public(rec),
            "active_version_id": self.current_version_id,
            "active_version": self._public(self.current_version()),
        }
        if not ok:
            out["error"] = copy.deepcopy(rec.get("build_error"))
            out["message"] = f"改参构建失败已记录为 {rec['version_id']}（status=failed）；生效版本仍为 {self.current_version_id}，旧模型文件未删除"
        else:
            out["message"] = f"改参成功：{rec['version_id']} 已通过并设为生效版本（parent={rec.get('parent_version_id')}）"
        return out

    def rollback(self, version_id: str | None = None) -> dict[str, Any]:
        """Roll back the active pointer to the previous passing version (or an explicit passing version)."""
        active = self.current_version()
        active_id = active["version_id"]
        passed_versions = [r for r in self.versions if r.get("status") == "passed"]
        if not passed_versions:
            raise VariantError("NO_PASSING_VERSION", "该工作区还没有任何通过版本，无法回退", 409)

        from_id = self.current_version_id or active_id
        if version_id is not None:
            target = next((r for r in self.versions if r["version_id"] == version_id), None)
            if target is None:
                raise VariantError(
                    "VERSION_NOT_FOUND",
                    f"version {version_id!r} 不存在于工作区 {self.workspace_id}",
                    404,
                    versions=[r["version_id"] for r in self.versions],
                )
            if target.get("status") != "passed":
                raise VariantError(
                    "TARGET_NOT_PASSING",
                    f"版本 {version_id} 状态为 {target.get('status')!r}，不能回退到失败版本",
                    422,
                    target_status=target.get("status"),
                )
            target_id = version_id
        else:
            active_seq = int(active.get("sequence", 0))
            earlier = [r for r in passed_versions if int(r.get("sequence", 0)) < active_seq]
            if not earlier:
                target = next(r for r in passed_versions if r["version_id"] == from_id) if from_id in {r["version_id"] for r in passed_versions} else passed_versions[-1]
                log = {
                    "timestamp": _now_iso(),
                    "from_version_id": from_id,
                    "to_version_id": target["version_id"],
                    "no_op": True,
                    "reason": "当前已是首个通过版本，无更早通过版本可回退",
                }
                self.data.setdefault("rollback_log", []).append(log)
                self._persist()
                return {
                    "ok": True,
                    "no_op": True,
                    "workspace_id": self.workspace_id,
                    "message": f"无需回退：当前生效版本 {from_id} 已是首个通过版本",
                    "from_version_id": from_id,
                    "to_version_id": target["version_id"],
                    "active_version_id": self.current_version_id,
                    "restored_version": self._public(target),
                }
            target = earlier[-1]
            target_id = target["version_id"]

        if target_id == from_id:
            log = {
                "timestamp": _now_iso(),
                "from_version_id": from_id,
                "to_version_id": target_id,
                "no_op": True,
                "reason": "目标版本即当前生效版本",
            }
            self.data.setdefault("rollback_log", []).append(log)
            self._persist()
            return {
                "ok": True,
                "no_op": True,
                "workspace_id": self.workspace_id,
                "message": f"无需回退：当前生效版本已是 {target_id}",
                "from_version_id": from_id,
                "to_version_id": target_id,
                "active_version_id": self.current_version_id,
                "restored_version": self._public(target),
            }

        self.data["current_version_id"] = target_id
        self.data["goal"] = target.get("goal", self.data.get("goal"))
        self.data["material_id"] = target.get("material_id", self.data.get("material_id"))
        self.data["process"] = target.get("process", self.data.get("process"))
        log = {
            "timestamp": _now_iso(),
            "from_version_id": from_id,
            "to_version_id": target_id,
            "no_op": False,
            "reason": "rollback to passing version",
        }
        self.data.setdefault("rollback_log", []).append(log)
        self._persist()
        return {
            "ok": True,
            "no_op": False,
            "workspace_id": self.workspace_id,
            "message": f"已回退：生效版本 {from_id} → {target_id}（历史版本与模型文件全部保留）",
            "from_version_id": from_id,
            "to_version_id": target_id,
            "active_version_id": self.current_version_id,
            "restored_version": self._public(target),
        }

    def history(self) -> dict[str, Any]:
        """Full version history with active flags (active version first-class too)."""
        versions = [self._public(r) for r in self.versions]
        active = self.current_version()
        return {
            "ok": True,
            "schema_version": "1.0",
            "module": "variant_workspace",
            "workspace_id": self.workspace_id,
            "family": self.family,
            "family_title": FAMILIES[self.family]["title"],
            "variant_id": self.variant_id,
            "variant_label": FAMILIES[self.family]["variants"][self.variant_id]["label"],
            "goal": self.data.get("goal"),
            "material_id": self.data.get("material_id"),
            "process": self.data.get("process"),
            "created_at": self.data.get("created_at"),
            "updated_at": self.data.get("updated_at"),
            "current_version_id": self.current_version_id,
            "active_version_id": self.current_version_id,
            "latest_version_id": self.versions[-1]["version_id"] if self.versions else None,
            "version_count": len(versions),
            "passed_count": sum(1 for r in versions if r["status"] == "passed"),
            "failed_count": sum(1 for r in versions if r["status"] == "failed"),
            "versions": versions,
            "active_version": self._public(active),
            "rollback_log": copy.deepcopy(self.data.get("rollback_log") or []),
        }


class VariantManager:
    """Registry/persister for workspaces + the multi-variant compare entry point."""

    def __init__(self, root_dir: str | Path, *, sandbox_config: Any | None = None):
        self.root_dir = Path(root_dir)
        self.sandbox_config = sandbox_config
        self._cache: dict[str, VariantWorkspace] = {}

    # ------------------------------------------------------------- workspace
    def _ws_dir(self, workspace_id: str) -> Path:
        if not isinstance(workspace_id, str) or not _WORKSPACE_ID_RE.match(workspace_id):
            raise VariantError("INVALID_WORKSPACE_ID", f"invalid workspace id {workspace_id!r}", 400)
        path = (self.root_dir / workspace_id).resolve()
        root = self.root_dir.resolve()
        if path != root and root not in path.parents:
            raise VariantError("INVALID_WORKSPACE_ID", "workspace path escapes root", 400)
        return self.root_dir / workspace_id

    def get_workspace(self, workspace_id: str) -> VariantWorkspace | None:
        try:
            ws_dir = self._ws_dir(workspace_id)
        except VariantError:
            return None
        if workspace_id in self._cache:
            return self._cache[workspace_id]
        meta = ws_dir / "workspace.json"
        if not meta.is_file():
            return None
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict) or data.get("workspace_id") != workspace_id:
            return None
        ws = VariantWorkspace(self.root_dir, data, sandbox_config=self.sandbox_config)
        self._cache[workspace_id] = ws
        return ws

    def _new_workspace_id(self) -> str:
        for _ in range(50):
            wid = f"vw_{uuid.uuid4().hex[:12]}"
            if wid not in self._cache and not (self.root_dir / wid).exists():
                return wid
        raise VariantError("WORKSPACE_ID_CONFLICT", "unable to allocate workspace id", 500)

    def _resolve_context(self, goal: str, material_id: str | None, process: str | None) -> tuple[str, str, str, list[str]]:
        if goal not in WEIGHT_PROFILES:
            raise VariantError("UNKNOWN_GOAL", f"unknown goal {goal!r}; allowed: {list(GOAL_IDS)}", 422)
        proc = "auto" if process in (None, "") else str(process)
        if proc not in PROCESS_IDS:
            raise VariantError("INVALID_PROCESS", f"invalid process {process!r}; allowed: {list(PROCESS_IDS)}", 422)
        defaults: list[str] = []
        mat = material_id
        if mat is None:
            if proc == "fdm_3d_print" or (proc == "auto" and goal == "print_friendly"):
                mat = "pla"
                defaults.append("material_id=pla（按 goal/工艺默认 FDM 材料）")
            else:
                mat = "aluminum_6061_t6"
                defaults.append("material_id=aluminum_6061_t6（按 goal/工艺默认 CNC 材料）")
        if get_material(mat) is None:
            raise VariantError("UNKNOWN_MATERIAL", f"unknown material_id {mat!r}; GET /api/v2/engineering/materials lists valid ids", 422)
        return goal, str(mat), proc, defaults

    def start_workspace(
        self,
        *,
        family: str,
        variant_id: str,
        params: Mapping[str, Any] | None = None,
        goal: str = "balanced",
        material_id: str | None = None,
        process: str | None = None,
        include_estimates: bool = False,
        cost_quantity: int = 1,
        load_case: Mapping[str, Any] | None = None,
        mating_parts: Any | None = None,
    ) -> VariantWorkspace:
        if family not in FAMILIES:
            raise VariantError("UNKNOWN_FAMILY", f"unknown family {family!r}; allowed: {sorted(FAMILIES)}", 422)
        if variant_id not in FAMILIES[family]["variants"]:
            raise VariantError(
                "UNKNOWN_VARIANT",
                f"unknown variant_id {variant_id!r} for family {family!r}; allowed: {list(FAMILIES[family]['variant_order'])}",
                422,
            )
        goal, mat, proc, _ = self._resolve_context(goal, material_id, process)
        merged = default_params(family, variant_id)
        if params:
            if not isinstance(params, Mapping):
                raise VariantError("INVALID_PARAMS", "params must be an object {name: number}", 422)
            for k, v in params.items():
                if k not in merged:
                    raise VariantError(
                        "UNKNOWN_PARAMETER",
                        f"unknown/not-applicable parameter {k!r} for {family}/{variant_id}; allowed: {sorted(merged)}",
                        422,
                    )
                if not _is_num(v):
                    raise VariantError("INVALID_PARAMETER_VALUE", f"parameter {k!r} must be a finite number, got {v!r}", 422)
                merged[k] = float(v)

        if isinstance(cost_quantity, bool) or not isinstance(cost_quantity, int) or cost_quantity < 1:
            raise VariantError("INVALID_QUANTITY", f"cost_quantity must be an integer >= 1, got {cost_quantity!r}", 422)
        if load_case is not None and not isinstance(load_case, Mapping):
            raise VariantError("INVALID_LOAD_CASE", "load_case must be an object (see stress.ANALYTICAL_CASES)", 422)
        if mating_parts is not None and (isinstance(mating_parts, (str, bytes, Mapping)) or not isinstance(mating_parts, (list, tuple))):
            raise VariantError("INVALID_MATING_PART", "mating_parts must be a list of part objects or strings", 422)
        wid = self._new_workspace_id()
        data = VariantWorkspace._new_data(
            wid, family=family, variant_id=variant_id, goal=goal, material_id=mat, process=proc
        )
        if include_estimates or cost_quantity != 1 or load_case is not None or mating_parts is not None:
            data["analysis_options"] = {
                "include_estimates": bool(include_estimates),
                "cost_quantity": int(cost_quantity),
                "load_case": copy.deepcopy(dict(load_case)) if load_case is not None else None,
                "mating_parts": copy.deepcopy(list(mating_parts)) if mating_parts is not None else None,
            }
        ws = VariantWorkspace(self.root_dir, data, sandbox_config=self.sandbox_config)
        self._cache[wid] = ws
        errors = validate_params(family, variant_id, merged)
        if errors:
            ws._append_failed_validation(
                attempted_params=merged,
                parent_version_id=None,
                edit_summary="initial build: default parameters",
                requested_edits=dict(params) if params else None,
                build_error={
                    "code": "PARAM_VALIDATION_FAILED",
                    "message": "初始参数校验未通过，未构建模型：" + "；".join(errors),
                    "errors": errors,
                },
                goal=goal,
                material_id=mat,
                process=proc,
            )
        else:
            ws._build_new_version(
                params=merged,
                parent_version_id=None,
                edit_summary="initial build: default parameters",
                requested_edits=dict(params) if params else None,
                goal=goal,
                material_id=mat,
                process=proc,
            )
        return ws

    # ------------------------------------------------------------- compare
    def compare(
        self,
        *,
        family: str = "mounting_plate",
        goal: str = "balanced",
        material_id: str | None = None,
        process: str | None = None,
        variants: list[str] | None = None,
        params: Mapping[str, Any] | None = None,
        include_advisor_report: bool = True,
    ) -> dict[str, Any]:
        if family not in FAMILIES:
            raise VariantError("UNKNOWN_FAMILY", f"unknown family {family!r}; allowed: {sorted(FAMILIES)}", 422)
        goal, mat, proc, defaults_applied = self._resolve_context(goal, material_id, process)
        fam = FAMILIES[family]
        if variants is None:
            selected = list(fam["variant_order"])
        else:
            if not isinstance(variants, list) or not variants:
                raise VariantError("INVALID_VARIANTS", "variants must be a non-empty list of variant ids", 422)
            if len(set(variants)) != len(variants):
                raise VariantError("INVALID_VARIANTS", "variants contains duplicates", 422)
            bad = [v for v in variants if v not in fam["variants"]]
            if bad:
                raise VariantError(
                    "UNKNOWN_VARIANT",
                    f"unknown variant(s) {bad} for family {family!r}; allowed: {list(fam['variant_order'])}",
                    422,
                )
            selected = list(variants)

        family_allowed: set[str] = set(fam["base_params"].keys())
        for vmeta in fam["variants"].values():
            family_allowed |= set(vmeta["extra_params"].keys())
        overrides: dict[str, float] = {}
        if params is not None:
            if not isinstance(params, Mapping):
                raise VariantError("INVALID_PARAMS", "params must be an object {name: number}", 422)
            for k, v in params.items():
                if k not in family_allowed:
                    raise VariantError("UNKNOWN_PARAMETER", f"unknown parameter {k!r} for family {family!r}; allowed: {sorted(family_allowed)}", 422)
                if not _is_num(v):
                    raise VariantError("INVALID_PARAMETER_VALUE", f"parameter {k!r} must be a finite number, got {v!r}", 422)
                overrides[k] = float(v)

        entries: list[dict[str, Any]] = []
        rows: list[dict[str, Any]] = []
        for vid in selected:
            vmeta = fam["variants"][vid]
            merged = default_params(family, vid)
            skipped = sorted(set(overrides.keys()) - set(merged.keys()))
            for k, v in overrides.items():
                if k in merged:
                    merged[k] = v
            ws = self.start_workspace(
                family=family, variant_id=vid, params=merged, goal=goal, material_id=mat, process=proc
            )
            rec = ws.current_version()
            entry = self._variant_entry(ws, rec, include_advisor_report=include_advisor_report)
            if skipped:
                entry["params_not_applicable_to_variant"] = skipped
            entries.append(entry)
            rows.append(self._table_row(entry))

        all_passed = all(e["status"] == "passed" for e in entries)
        distinctness = self._distinctness(entries)
        ranking = []
        scored = [e for e in entries if e.get("total_score") is not None]
        for rank, e in enumerate(sorted(scored, key=lambda x: (-float(x["total_score"]), x["variant_id"])), start=1):
            ranking.append(
                {
                    "rank": rank,
                    "variant_id": e["variant_id"],
                    "label": e["label"],
                    "total_score": e["total_score"],
                    "status": e["status"],
                }
            )
        result: dict[str, Any] = {
            "ok": all_passed,
            "schema_version": "1.0",
            "module": "multi_variant_compare",
            "family": family,
            "family_title": fam["title"],
            "family_summary": fam["summary"],
            "goal": goal,
            "goal_label": GOAL_LABELS.get(goal, goal),
            "material_id": mat,
            "process_requested": proc,
            "defaults_applied": defaults_applied,
            "variant_count": len(entries),
            "variants": entries,
            "comparison_table": rows,
            "distinctness": distinctness,
            "ranking": ranking,
            "goal_profile": {
                "goal": goal,
                "weights": {k: round(float(v), 6) for k, v in WEIGHT_PROFILES[goal].items()},
                "rubric": copy.deepcopy(SCORING_RUBRIC),
            },
            "honesty_note": (
                "每套方案都真走 build123d 沙箱建模并导出 part.step + part.stl，体积/质量/质心/包络均为 B-rep/trimesh 实测；"
                "打分只覆盖可验证几何/工艺项，status=unavailable 的项（fea_stress/interference_check/cost_estimate 等）"
                "已从分母排除并在 excluded_unavailable_items 列出，绝不按 0 分计。刚度/强度优势未经 FEA 验证，不作结论。"
            ),
        }
        if not all_passed:
            failed = [e["variant_id"] for e in entries if e["status"] != "passed"]
            result["failed_variants"] = failed
        return result

    # ------------------------------------------------------------- compare deep (B6)
    def compare_deep(self, **kwargs: Any) -> dict[str, Any]:
        """Option B round 6: same-part deep comparison (unified metrics, coverage, Pareto)."""
        from ais.engineering.variant_compare_deep import compare_deep

        return compare_deep(self, **kwargs)

    def compare_deep_profiles(self, **kwargs: Any) -> dict[str, Any]:
        """Option B round 6: build once, score under multiple weight profiles side by side."""
        from ais.engineering.variant_compare_deep import compare_deep_profiles

        return compare_deep_profiles(self, **kwargs)

    @staticmethod
    def _variant_entry(ws: VariantWorkspace, rec: Mapping[str, Any], *, include_advisor_report: bool) -> dict[str, Any]:
        meas = rec.get("measurement") or {}
        report = rec.get("advisor_report") or {}
        geom = report.get("geometry") if isinstance(report.get("geometry"), Mapping) else {}
        items = report.get("items") if isinstance(report.get("items"), Mapping) else {}
        mass_item = items.get("mass_g") if isinstance(items.get("mass_g"), Mapping) else {}
        mass_details = mass_item.get("details") if isinstance(mass_item.get("details"), Mapping) else {}
        sc = rec.get("scoring")
        vol = meas.get("volume", meas.get("volume_mm3"))
        area = meas.get("area", meas.get("surface_area_mm2"))
        bbox = meas.get("bbox_size_mm", meas.get("bbox_size"))
        summary = {
            "volume_mm3": round(float(vol), 4) if _is_num(vol) else None,
            "volume_cm3": round(float(vol) / 1000.0, 6) if _is_num(vol) else None,
            "surface_area_mm2": round(float(area), 4) if _is_num(area) else None,
            "bbox_size_mm": _round_list(bbox),
            "center_of_mass_mm": _round_list(geom.get("center_of_mass_mm")),
            "mass_g_typical": mass_item.get("value"),
            "mass_range_g": mass_details.get("range_g"),
            "hole_count": len(meas.get("holes") or []),
            "boss_count": len(meas.get("bosses") or []),
            "fillet_radii_mm": sorted({round(float(r), 4) for r in (meas.get("fillet_radii") or [])}),
            "shape_valid": meas.get("shape_valid"),
            "solid_count": meas.get("solid_count"),
            "watertight": geom.get("watertight"),
        }
        entry: dict[str, Any] = {
            "variant_id": ws.variant_id,
            "label": FAMILIES[ws.family]["variants"][ws.variant_id]["label"],
            "description": FAMILIES[ws.family]["variants"][ws.variant_id]["description"],
            "topology_features": list(FAMILIES[ws.family]["variants"][ws.variant_id]["topology_features"]),
            "workspace_id": ws.workspace_id,
            "version_id": rec["version_id"],
            "status": rec["status"],
            "params": copy.deepcopy(rec.get("params")),
            "measurement": copy.deepcopy(meas) if meas else None,
            "measurement_summary": summary,
            "artifacts": {"step_path": rec.get("step_path"), "stl_path": rec.get("stl_path")},
            "advisor_summary": {
                "process": report.get("process"),
                "material_id": (report.get("material") or {}).get("id") if isinstance(report.get("material"), Mapping) else None,
                "counts": (report.get("summary") or {}).get("counts") if isinstance(report.get("summary"), Mapping) else None,
                "warnings": (report.get("summary") or {}).get("warnings") if isinstance(report.get("summary"), Mapping) else None,
                "unavailable": (report.get("summary") or {}).get("unavailable") if isinstance(report.get("summary"), Mapping) else None,
            },
            "scoring": copy.deepcopy(sc),
            "total_score": sc.get("total_score") if isinstance(sc, Mapping) else None,
            "coverage": copy.deepcopy(sc.get("coverage_ratio")) if isinstance(sc, Mapping) else None,
            "excluded_unavailable_items": copy.deepcopy(sc.get("excluded_unavailable_items")) if isinstance(sc, Mapping) else [],
            "build_error": copy.deepcopy(rec.get("build_error")),
        }
        if include_advisor_report:
            entry["advisor_report"] = copy.deepcopy(report)
        return entry

    @staticmethod
    def _table_row(entry: Mapping[str, Any]) -> dict[str, Any]:
        s = entry.get("measurement_summary") or {}
        sc = entry.get("scoring") if isinstance(entry.get("scoring"), Mapping) else {}
        excluded = entry.get("excluded_unavailable_items") or []
        return {
            "variant_id": entry["variant_id"],
            "label": entry["label"],
            "status": entry["status"],
            "volume_mm3": s.get("volume_mm3"),
            "volume_cm3": s.get("volume_cm3"),
            "mass_g": s.get("mass_g_typical"),
            "mass_range_g": s.get("mass_range_g"),
            "surface_area_mm2": s.get("surface_area_mm2"),
            "bbox_size_mm": s.get("bbox_size_mm"),
            "center_of_mass_mm": s.get("center_of_mass_mm"),
            "hole_count": s.get("hole_count"),
            "boss_count": s.get("boss_count"),
            "fillet_radii_mm": s.get("fillet_radii_mm"),
            "total_score": entry.get("total_score"),
            "coverage_label": (sc.get("coverage_ratio") or {}).get("label") if isinstance(sc.get("coverage_ratio"), Mapping) else None,
            "excluded_unavailable_item_ids": [x.get("id") for x in excluded],
            "warnings": (entry.get("advisor_summary") or {}).get("warnings"),
        }

    @staticmethod
    def _distinctness(entries: list[dict[str, Any]]) -> dict[str, Any]:
        def rel(a: float | None, b: float | None) -> float | None:
            if a is None or b is None:
                return None
            den = max(abs(float(a)), abs(float(b)), 1e-12)
            return round(abs(float(a) - float(b)) / den, 6)

        vol_pairs: dict[str, float | None] = {}
        area_pairs: dict[str, float | None] = {}
        for i in range(len(entries)):
            for j in range(i + 1, len(entries)):
                a, b = entries[i], entries[j]
                key = f"{a['variant_id']}__{b['variant_id']}"
                sa = a.get("measurement_summary") or {}
                sb = b.get("measurement_summary") or {}
                vol_pairs[key] = rel(sa.get("volume_mm3"), sb.get("volume_mm3"))
                area_pairs[key] = rel(sa.get("surface_area_mm2"), sb.get("surface_area_mm2"))

        by_vol = [e for e in entries if (e.get("measurement_summary") or {}).get("volume_mm3") is not None]
        ordered = sorted(by_vol, key=lambda e: float(e["measurement_summary"]["volume_mm3"]))
        vol_diffs = [d for d in vol_pairs.values() if d is not None]
        distinct = bool(len(entries) >= 2 and vol_diffs and all(d > 0.01 for d in vol_diffs))
        sig: dict[str, Any] = {}
        for e in entries:
            s = e.get("measurement_summary") or {}
            sig[e["variant_id"]] = {
                "volume_mm3": s.get("volume_mm3"),
                "surface_area_mm2": s.get("surface_area_mm2"),
                "bbox_size_mm": s.get("bbox_size_mm"),
                "hole_count": s.get("hole_count"),
                "boss_count": s.get("boss_count"),
                "fillet_radii_mm": s.get("fillet_radii_mm"),
            }
        return {
            "volume_pairwise_rel_diff": vol_pairs,
            "surface_area_pairwise_rel_diff": area_pairs,
            "all_volumes_distinct_gt_1pct": distinct,
            "volume_order_low_to_high": [e["variant_id"] for e in ordered],
            "topology_signature": sig,
            "note": "两两体积相对差均 >1% 视为真实体积不同的方案（不是同一模型改孔径凑数）；另附表面积/孔数/凸台数/包围盒拓扑签名",
        }


__all__ = ["VariantError", "VariantManager", "VariantWorkspace"]
