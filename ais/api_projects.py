"""C6 项目 / 版本工作台 HTTP API（独立 router 工厂）。

**统一挂载棒起已挂载进 ``ais/server.py``**（``MOUNTED_IN_SERVER = True``；
C6 阶段曾不挂载，挂载棒补齐最小挂载 + 主应用端到端 E2E；**无 C6/C7 专属前端 UI 面板**）。

路由（前缀 ``/api/v2/projects``，纯本地 stdlib JSON 持久化，零外呼、零密钥）::

    GET    /api/v2/projects                              项目列表（默认不含已归档；?include_archived=true）
    POST   /api/v2/projects                              建项目 {name, description?, project_id?}
    GET    /api/v2/projects/{project_id}                 项目详情（含分支头指针）
    PATCH  /api/v2/projects/{project_id}                 重命名 / 改描述 {name?, description?}
    DELETE /api/v2/projects/{project_id}                 软删（仅归档，绝不删除磁盘文件）
    POST   /api/v2/projects/{project_id}/restore         恢复已归档项目
    GET    /api/v2/projects/{project_id}/branches        分支列表（含头版本摘要与提交计数）
    POST   /api/v2/projects/{project_id}/branches        从任意历史版本切新分支 {name, from_version_id?, note?}
    GET    /api/v2/projects/{project_id}/versions        版本列表（?branch=... 只列该分支父链）
    POST   /api/v2/projects/{project_id}/versions        提交不可变快照版本 {branch?, params, metrics?, checks?, message?, author?}
    GET    /api/v2/projects/{project_id}/versions/{vid}  读取单个版本快照（重算 SHA-256）
    GET    /api/v2/projects/{project_id}/diff?from=&to=  跨版本 / 跨分支结构化 diff
    POST   /api/v2/projects/{project_id}/rollback        安全回退（新增回退快照，绝不销毁历史）
    GET    /api/v2/projects/{project_id}/integrity       逐版本哈希与引用完整性自检

错误信封统一为 ``{"ok": false, "module": "project_version_workbench", "error": {"code", "message", ...}}``。
状态码约定：400 非法 ID / 分支名 / 路径穿越；403 符号链接逃逸；404 项目 / 分支 / 版本不存在；
409 冲突（重复项目或分支、回退到当前头、``VERSION_CORRUPTED`` 哈希校验失败、已归档写操作）；
422 请求语义校验失败（Pydantic 结构错误同样返回 422）。

根目录解析顺序：``request.app.state.project_workbench`` 注入实例 → 环境变量
``AIS_PROJECTS_DIR`` → ``request.app.state.settings.data_dir / "projects_workbench"`` →
``./data/projects_workbench``。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ais.projects.workbench import (
    DEFAULT_AUTHOR,
    DEFAULT_BRANCH,
    ENV_PROJECTS_DIR,
    MODULE_NAME,
    SCHEMA_VERSION,
    ProjectWorkbench,
    WorkbenchError,
)

ROUTER_PREFIX = "/api/v2/projects"
MOUNTED_IN_SERVER = True


def _success(content: dict[str, Any] | None = None) -> JSONResponse:
    body: dict[str, Any] = {"ok": True, "schema_version": SCHEMA_VERSION, "module": MODULE_NAME}
    if content:
        body.update(content)
    return JSONResponse(status_code=200, content=body)


def _error_from(exc: WorkbenchError) -> JSONResponse:
    body = {"ok": False, "module": MODULE_NAME, "error": exc.to_error()}
    return JSONResponse(status_code=exc.status_code, content=body)


def _error(status_code: int, code: str, message: str, **extra: Any) -> JSONResponse:
    err: dict[str, Any] = {"code": code, "message": message}
    err.update({k: v for k, v in extra.items() if v is not None})
    return JSONResponse(status_code=status_code, content={"ok": False, "module": MODULE_NAME, "error": err})


class CreateProjectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    project_id: str | None = Field(default=None, max_length=64)


class UpdateProjectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=500)


class CreateBranchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    from_version_id: str | None = Field(default=None, max_length=16)
    note: str = Field(default="", max_length=200)


class CommitVersionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    branch: str = Field(default=DEFAULT_BRANCH, min_length=1, max_length=64)
    params: dict[str, Any]
    metrics: dict[str, Any] | None = None
    checks: dict[str, Any] | None = None
    message: str = Field(default="", max_length=500)
    author: str = Field(default=DEFAULT_AUTHOR, max_length=80)
    expected_parent_version_id: str | None = Field(default=None, max_length=16)


class RollbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    branch: str = Field(default=DEFAULT_BRANCH, min_length=1, max_length=64)
    target_version_id: str = Field(min_length=1, max_length=16)
    message: str | None = Field(default=None, max_length=500)
    author: str = Field(default=DEFAULT_AUTHOR, max_length=80)


def _get_workbench(request: Request) -> ProjectWorkbench:
    existing = getattr(request.app.state, "project_workbench", None)
    if isinstance(existing, ProjectWorkbench):
        return existing
    env_root = os.environ.get(ENV_PROJECTS_DIR, "").strip()
    if env_root:
        wb = ProjectWorkbench(env_root)
    else:
        settings = getattr(request.app.state, "settings", None)
        base = getattr(settings, "data_dir", None) if settings is not None else None
        wb = ProjectWorkbench(Path(base) / "projects_workbench") if base is not None else ProjectWorkbench()
    request.app.state.project_workbench = wb
    return wb


def build_projects_router() -> APIRouter:
    """构造项目 / 版本工作台路由（已由 ``ais.server.create_app`` 挂载到主应用）。"""
    api = APIRouter(prefix=ROUTER_PREFIX, tags=["projects-workbench"])

    @api.get("")
    def list_projects(request: Request, include_archived: bool = False) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            projects = wb.list_projects(include_archived=bool(include_archived))
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success({"count": len(projects), "projects": projects})

    @api.post("")
    def create_project(payload: CreateProjectIn, request: Request) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            project = wb.create_project(payload.name, project_id=payload.project_id, description=payload.description)
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success({"project": project})

    @api.get("/{project_id}")
    def get_project(project_id: str, request: Request) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            project = wb.get_project(project_id)
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success({"project": project})

    @api.patch("/{project_id}")
    def update_project(project_id: str, payload: UpdateProjectIn, request: Request) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            project = wb.update_project(project_id, name=payload.name, description=payload.description)
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success({"project": project})

    @api.delete("/{project_id}")
    def delete_project(project_id: str, request: Request) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            project = wb.delete_project(project_id)
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success(
            {
                "project": project,
                "soft_delete": True,
                "files_removed": False,
                "note": "软删仅归档，不删除任何版本文件；本模块不提供硬删除",
            }
        )

    @api.post("/{project_id}/restore")
    def restore_project(project_id: str, request: Request) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            project = wb.restore_project(project_id)
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success({"project": project})

    @api.get("/{project_id}/branches")
    def list_branches(project_id: str, request: Request) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            branches = wb.list_branches(project_id)
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success({"project_id": project_id, "count": len(branches), "branches": branches})

    @api.post("/{project_id}/branches")
    def create_branch(project_id: str, payload: CreateBranchIn, request: Request) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            branch = wb.create_branch(
                project_id, payload.name, from_version_id=payload.from_version_id, note=payload.note
            )
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success({"branch": branch})

    @api.get("/{project_id}/versions")
    def list_versions(project_id: str, request: Request, branch: str | None = None) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            versions = wb.list_versions(project_id, branch=branch)
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success({"project_id": project_id, "branch": branch, "count": len(versions), "versions": versions})

    @api.post("/{project_id}/versions")
    def commit_version(project_id: str, payload: CommitVersionIn, request: Request) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            record = wb.commit_version(
                project_id,
                branch=payload.branch,
                params=payload.params,
                metrics=payload.metrics,
                checks=payload.checks,
                message=payload.message,
                author=payload.author,
                expected_parent_version_id=payload.expected_parent_version_id,
            )
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success({"version": record})

    @api.get("/{project_id}/versions/{version_id}")
    def get_version(project_id: str, version_id: str, request: Request) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            record = wb.get_version(project_id, version_id)
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success({"version": record})

    @api.get("/{project_id}/diff")
    def diff_versions(
        project_id: str,
        request: Request,
        from_version_id: str = Query(..., alias="from", description="基准版本 ID，如 v1"),
        to_version_id: str = Query(..., alias="to", description="对比版本 ID，如 v2"),
    ) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            diff = wb.diff_versions(project_id, from_version_id, to_version_id)
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success({"diff": diff})

    @api.post("/{project_id}/rollback")
    def rollback(project_id: str, payload: RollbackIn, request: Request) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            result = wb.rollback_to(
                project_id,
                payload.branch,
                payload.target_version_id,
                author=payload.author,
                message=payload.message,
            )
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success(result)

    @api.get("/{project_id}/integrity")
    def integrity(project_id: str, request: Request) -> JSONResponse:
        wb = _get_workbench(request)
        try:
            report = wb.verify_integrity(project_id)
        except WorkbenchError as exc:
            return _error_from(exc)
        return _success({"integrity": report})

    return api


__all__ = [
    "ROUTER_PREFIX",
    "MOUNTED_IN_SERVER",
    "build_projects_router",
    "CreateProjectIn",
    "UpdateProjectIn",
    "CreateBranchIn",
    "CommitVersionIn",
    "RollbackIn",
]
