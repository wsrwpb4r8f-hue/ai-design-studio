"""HTTP API for D4 工程文档补齐（模块 K）—— 5 项确定性工程文档生成。

**本模块不挂载进 ``ais/server.py``**（``MOUNTED_IN_SERVER = False``；相对基线
``ais/server.py`` 严格 0 字节改动，待神里绫华审阅后再决定挂载）。

路由（前缀 ``/api/v2/docs``，只读、离线、零外呼、零密钥）::

    GET  /api/v2/docs/capabilities       5 项能力清单 / 常量 / 声明（不触碰几何）
    POST /api/v2/docs/section-view       剖视图 SVG（真实 STEP 平面切割 + 45° 剖面线 + 标注）
    POST /api/v2/docs/detail-view        局部放大图 SVG（圆盘数学裁剪 + 放大圆框 + 真实尺寸标注）
    POST /api/v2/docs/assembly-guide     装配说明 Markdown（真实干涉检查 + BOM + 可选公差链）
    POST /api/v2/docs/design-report      设计说明书 Markdown（几何实测 + 知识库机检 + 可选成本/解析应力）
    POST /api/v2/docs/dfm-advice         加工建议 Markdown + JSON（FDM / CNC / 钣金 + 知识库联动）

几何来源（四选一）::

    {"step_path": "/abs/path/part.step"}   # 必须在 docs 白名单目录内（app.state.docs_allowed_roots）
    {"stl_path": "/abs/path/part.stl"}     # 仅 design-report / dfm-advice
    {"fixture": "P01"}                     # 受控夹具 P01..P10（沙箱真建 STEP）
    {"measurement": {...}} / {"part_spec": {...}}   # 仅 design-report / dfm-advice

下载：各端点支持 ``?download=1``（dfm-advice 用 ``?download=markdown|json``）返回附件流；
默认返回 JSON（含生成内容、实测摘要、SHA-256）。

错误信封统一为 ``{"ok": false, "module": ..., "error": {"code", "message", ...}}``；
路径穿越 400 ``PATH_TRAVERSAL_DETECTED``、白名单外 / 符号链接逃逸 403 ``PATH_NOT_ALLOWED``、
缺文件 404 ``FILE_NOT_FOUND``、空文件 422 ``EMPTY_FILE``、参数/空输入/越界 422。
错误消息绝不回显完整本机路径。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ais.docs_gen import (
    DocsGenError,
    generate_assembly_guide,
    generate_design_report,
    generate_detail_view_svg,
    generate_dfm_advice,
    generate_section_view_svg,
)
from ais.docs_gen.common import AXES, PAGE_SIZES_MM, SCHEMA_VERSION, VIEW_NAMES
from ais.docs_gen.dfm_advice import DFM_DISCLAIMER, DFM_PROCESSES, PROCESS_LABELS
from ais.engineering.cost_estimator import COST_DISCLAIMER
from ais.engineering.knowledge_base import KB_DISCLAIMER
from ais.engineering.stress import ANALYTICAL_DISCLAIMER

MODULE_NAME = "engineering_docs_api"
ROUTER_PREFIX = "/api/v2/docs"
MOUNTED_IN_SERVER = False

ALLOWED_ROOTS_ENV = "AIS_DOCS_ALLOWED_ROOTS"
MAX_PATH_LEN = 1024
_FIXTURE_RE = re.compile(r"^P(0[1-9]|10)$")
_FILENAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

_STEP_SUFFIXES = (".step", ".stp")
_STL_SUFFIXES = (".stl",)

_STATUS_BY_CODE: dict[str, int] = {
    "STEP_NOT_FOUND": 404,
    "FILE_NOT_FOUND": 404,
    "GEOMETRY_NOT_FOUND": 404,
    "FIXTURE_NOT_FOUND": 404,
    "PATH_TRAVERSAL_DETECTED": 400,
    "INVALID_PATH": 400,
    "PATH_NOT_ALLOWED": 403,
    "SANDBOX_UNAVAILABLE": 503,
    "FIXTURE_BUILD_FAILED": 422,
    "UNSUPPORTED_FORMAT": 422,
    "EMPTY_FILE": 422,
}

_FIXTURE_NAMES = ["P01", "P02", "P03", "P04", "P05", "P06", "P07", "P08", "P09", "P10"]


def _error(status_code: int, code: str, message: str, **extra: Any) -> JSONResponse:
    body: dict[str, Any] = {"ok": False, "module": MODULE_NAME, "error": {"code": code, "message": message}}
    if extra:
        body["error"].update(extra)
    return JSONResponse(status_code=status_code, content=body)


def _from_docsgen(exc: DocsGenError) -> JSONResponse:
    status = _STATUS_BY_CODE.get(exc.code, 422)
    return _error(status, exc.code, exc.message, **exc.details)


def _download_filename(stem: str, suffix: str) -> str:
    clean = _FILENAME_UNSAFE.sub("_", stem or "").strip("._-") or "part"
    return f"{clean[:64]}{suffix}"


# --------------------------------------------------------------------------- #
# 路径安全（独立白名单：app.state.docs_allowed_roots > AIS_DOCS_ALLOWED_ROOTS > settings.data_dir）
# --------------------------------------------------------------------------- #
def _allowed_roots(request: Request) -> list[Path]:
    roots: list[Path] = []
    state_roots = getattr(request.app.state, "docs_allowed_roots", None)
    if state_roots:
        roots = [Path(r) for r in state_roots]
    elif os.environ.get(ALLOWED_ROOTS_ENV, "").strip():
        roots = [Path(p) for p in os.environ[ALLOWED_ROOTS_ENV].split(os.pathsep) if p.strip()]
    else:
        settings = getattr(request.app.state, "settings", None)
        data_dir = getattr(settings, "data_dir", None) if settings is not None else None
        if data_dir is not None:
            roots = [Path(data_dir)]
    resolved: list[Path] = []
    for r in roots:
        try:
            resolved.append(r.expanduser().resolve())
        except OSError:  # pragma: no cover - 防御
            continue
    return resolved


def _validate_path_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DocsGenError("INVALID_PATH", f"{field} must be a non-empty absolute path string", field=field)
    if len(value) > MAX_PATH_LEN:
        raise DocsGenError("INVALID_PATH", f"{field} exceeds {MAX_PATH_LEN} characters", field=field)
    if _CONTROL_RE.search(value):
        raise DocsGenError("PATH_TRAVERSAL_DETECTED", f"{field} contains NUL/CR/LF or other control characters", field=field)
    parts = re.split(r"[\\/]+", value)
    if ".." in parts:
        raise DocsGenError("PATH_TRAVERSAL_DETECTED", f"{field} contains a '..' traversal segment", field=field)
    if not (value.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", value) or value.startswith("\\\\")):
        raise DocsGenError("INVALID_PATH", f"{field} must be an absolute path", field=field)
    return value


def _resolve_geometry_path(request: Request, value: Any, field: str, suffixes: tuple[str, ...]) -> Path:
    text = _validate_path_text(value, field)
    try:
        candidate = Path(text).resolve()
    except OSError:  # pragma: no cover - 防御
        raise DocsGenError("INVALID_PATH", f"{field} cannot be resolved", field=field) from None
    roots = _allowed_roots(request)
    if not roots:
        raise DocsGenError(
            "PATH_NOT_ALLOWED",
            f"{field} is not allowed: no docs allowed roots configured "
            f"(set app.state.docs_allowed_roots or {ALLOWED_ROOTS_ENV})",
            field=field,
        )
    inside = any(candidate == root or root in candidate.parents for root in roots)
    if not inside:
        raise DocsGenError(
            "PATH_NOT_ALLOWED",
            f"{field} is outside the docs allowed roots",
            field=field,
        )
    if not text.lower().endswith(suffixes):
        raise DocsGenError(
            "UNSUPPORTED_FORMAT",
            f"{field} must end with one of {list(suffixes)}",
            field=field,
            allowed=list(suffixes),
        )
    if not candidate.is_file():
        raise DocsGenError("FILE_NOT_FOUND", f"{field} file not found: {candidate.name}", field=field)
    try:
        size = candidate.stat().st_size
    except OSError:  # pragma: no cover - 防御
        raise DocsGenError("FILE_NOT_FOUND", f"{field} file is not readable: {candidate.name}", field=field) from None
    if size == 0:
        raise DocsGenError("EMPTY_FILE", f"{field} file is empty: {candidate.name}", field=field)
    return candidate


def _load_spec_fixture(name: Any) -> dict[str, Any]:
    if not isinstance(name, str) or not _FIXTURE_RE.match(name):
        raise DocsGenError("FIXTURE_NOT_FOUND", f"reference fixture {name!r} is not available", available=_FIXTURE_NAMES)
    from ais.api_export import _fixtures_dir

    spec_file = _fixtures_dir() / f"{name}.json"
    if not spec_file.is_file():
        raise DocsGenError("FIXTURE_NOT_FOUND", f"reference fixture {name!r} is not available", available=_FIXTURE_NAMES)
    try:
        return json.loads(spec_file.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raise DocsGenError("FIXTURE_NOT_FOUND", f"reference fixture {name!r} could not be read") from None


def _build_fixture_step(request: Request, fixture: Any) -> tuple[str, Path]:
    """Build a controlled reference fixture (P01..P10) in the sandbox; returns (step_path, tmp_dir)."""
    if not isinstance(fixture, str) or not _FIXTURE_RE.match(fixture):
        raise DocsGenError("FIXTURE_NOT_FOUND", f"reference fixture {fixture!r} is not available", available=_FIXTURE_NAMES)
    spec = _load_spec_fixture(fixture)
    from ais.api_export import _fixture_spec

    try:
        _, script = _fixture_spec(fixture)
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", "FIXTURE_NOT_FOUND")
        msg = getattr(exc, "message", str(exc))
        raise DocsGenError(str(code), str(msg)) from None
    sandbox_config = getattr(request.app.state, "sandbox_config", None)
    if sandbox_config is None:
        raise DocsGenError("SANDBOX_UNAVAILABLE", "sandbox config is not available on this server")
    from ais.pipeline.parametric import run_part

    tmp = Path(tempfile.mkdtemp(prefix="ais-docs-fixture-"))
    try:
        run = run_part(spec, script, artifact_dir=str(tmp), sandbox_config=sandbox_config)
        build = run.build or {}
        step_path = build.get("step_path")
        if not build.get("ok") or not step_path or not Path(step_path).is_file():
            raise DocsGenError("FIXTURE_BUILD_FAILED", f"reference fixture {fixture} did not build a STEP artifact")
        return str(step_path), tmp
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


# --------------------------------------------------------------------------- #
# Pydantic models（数值字段用 Any 以便走结构化 DocsGenError 校验）
# --------------------------------------------------------------------------- #
class SectionViewIn(BaseModel):
    step_path: str | None = Field(default=None, max_length=MAX_PATH_LEN)
    fixture: str | None = Field(default=None, max_length=32)
    axis: Any = "z"
    offset_mm: Any = 0.0
    part_name: str | None = Field(default=None, max_length=160)
    material_id: str | None = Field(default=None, max_length=80)
    scale: Any = "auto"
    page: Any = "A4"
    date: str | None = Field(default=None, max_length=32)
    section_label: Any = "A-A"
    download: bool = False


class DetailViewIn(BaseModel):
    step_path: str | None = Field(default=None, max_length=MAX_PATH_LEN)
    fixture: str | None = Field(default=None, max_length=32)
    view: Any = "front"
    section_axis: Any = None
    section_offset_mm: Any = 0.0
    center: Any = None
    radius_mm: Any = None
    magnification: Any = 2.0
    label: Any = "I"
    include_hidden: bool = False
    part_name: str | None = Field(default=None, max_length=160)
    page: Any = "A4"
    date: str | None = Field(default=None, max_length=32)
    download: bool = False


class AssemblyGuideIn(BaseModel):
    assembly_name: str = Field(default="装配体", max_length=160)
    parts: list[dict[str, Any]] | None = None
    tolerance_stack: dict[str, Any] | None = None
    date: str | None = Field(default=None, max_length=32)
    download: bool = False


class DesignReportIn(BaseModel):
    part_name: str | None = Field(default=None, max_length=160)
    part_spec: dict[str, Any] | None = None
    spec_fixture: str | None = Field(default=None, max_length=32)
    step_path: str | None = Field(default=None, max_length=1024)
    stl_path: str | None = Field(default=None, max_length=1024)
    fixture: str | None = Field(default=None, max_length=32)
    measurement: dict[str, Any] | None = None
    material_id: str | None = Field(default=None, max_length=80)
    process: Any = "auto"
    include_cost: bool = False
    cost_quantity: Any = 1
    load_case: dict[str, Any] | None = None
    design_intent: str | None = Field(default=None, max_length=4000)
    revisions: list[Any] | None = None
    drawing_number: str | None = Field(default=None, max_length=120)
    date: str | None = Field(default=None, max_length=32)
    download: bool = False


class DfmAdviceIn(BaseModel):
    process: Any = None
    material_id: str | None = Field(default=None, max_length=80)
    part_name: str | None = Field(default=None, max_length=160)
    part_spec: dict[str, Any] | None = None
    spec_fixture: str | None = Field(default=None, max_length=32)
    step_path: str | None = Field(default=None, max_length=1024)
    stl_path: str | None = Field(default=None, max_length=1024)
    fixture: str | None = Field(default=None, max_length=32)
    measurement: dict[str, Any] | None = None
    metrics: dict[str, Any] | None = None
    date: str | None = Field(default=None, max_length=32)
    download: str | None = Field(default=None, max_length=16)


# --------------------------------------------------------------------------- #
# 能力清单
# --------------------------------------------------------------------------- #
def docs_capabilities() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "module": MODULE_NAME,
        "router_prefix": ROUTER_PREFIX,
        "mounted_in_server": MOUNTED_IN_SERVER,
        "mount_status": "not_mounted_by_d4_awaiting_review",
        "offline": True,
        "outbound_network": False,
        "new_dependencies": False,
        "requires_api_key": False,
        "deterministic": True,
        "endpoints": [
            {"method": "GET", "path": f"{ROUTER_PREFIX}/capabilities", "id": "capabilities"},
            {"method": "POST", "path": f"{ROUTER_PREFIX}/section-view", "id": "section_view", "format": "image/svg+xml"},
            {"method": "POST", "path": f"{ROUTER_PREFIX}/detail-view", "id": "detail_view", "format": "image/svg+xml"},
            {"method": "POST", "path": f"{ROUTER_PREFIX}/assembly-guide", "id": "assembly_guide", "format": "text/markdown"},
            {"method": "POST", "path": f"{ROUTER_PREFIX}/design-report", "id": "design_report", "format": "text/markdown"},
            {"method": "POST", "path": f"{ROUTER_PREFIX}/dfm-advice", "id": "dfm_advice", "format": "text/markdown+application/json"},
        ],
        "deliverables": [
            {
                "id": "section_view",
                "title": "剖视图 SVG（Section View SVG）",
                "endpoint": f"POST {ROUTER_PREFIX}/section-view",
                "media_type": "image/svg+xml",
                "features": [
                    "真实 STEP B-rep 在 X/Y/Z 平面指定偏移 mm 处 OCCT 平面切割，提取封闭断面环（外环 + 内孔环）",
                    "45° 标准斜线剖面线（even-odd 配对，自动挖空内孔）",
                    "粗实线断面轮廓 + 点划线对称中心线 / 孔中心十字",
                    "标注 A-A 剖视图（比例 / 偏移 mm / 断面积估算 mm²）+ 实测总宽高尺寸",
                ],
                "inputs": ["step_path | fixture"],
                "parameters": {"axis": list(AXES), "offset_mm": "plane offset in mm", "scale": "auto | positive number"},
            },
            {
                "id": "detail_view",
                "title": "局部放大图 SVG（Detail View SVG）",
                "endpoint": f"POST {ROUTER_PREFIX}/detail-view",
                "media_type": "image/svg+xml",
                "features": [
                    "源几何可选主视图 HLR 投影（front/top/right/iso）或剖视图断面环",
                    "选定圆心与半径，解析线段-圆盘求交，数学裁剪全部内部几何不越界",
                    "放大圆框 + 点划中心线 + 虚线引出标注 I (2:1) / 4:1 …",
                    "真实尺寸标注：标注值为模型真实 mm，图面长度 = 真实值 × 放大倍数",
                ],
                "inputs": ["step_path | fixture", "radius_mm", "center [u,v] (optional → bbox center)", "magnification"],
                "parameters": {"view": list(VIEW_NAMES), "page": list(PAGE_SIZES_MM)},
            },
            {
                "id": "assembly_guide",
                "title": "装配说明（Assembly Guide，Markdown）",
                "endpoint": f"POST {ROUTER_PREFIX}/assembly-guide",
                "media_type": "text/markdown",
                "features": [
                    "真实装配体零件清单（BOM 表格 + 总重/区间 + 不完整行）",
                    "确定性建议装配顺序与步骤（基准件 → 结构件 → 紧固件 → 总检）",
                    "紧固件/材料工艺配合提醒 + 知识库装配配合规则引用",
                    "真实干涉检查摘要（干涉/接触/无干涉/不可用）+ 可选公差链 WC/RSS 摘要 + 验收要点与安全提示",
                ],
                "inputs": ["parts[] (part_id + step_path/stl_path/material_id/transform…)", "tolerance_stack (optional)"],
            },
            {
                "id": "design_report",
                "title": "设计说明书（Design Report，Markdown）",
                "endpoint": f"POST {ROUTER_PREFIX}/design-report",
                "media_type": "text/markdown",
                "features": [
                    "项目/零件名称、原始意图、核心尺寸 / 材料 / 工艺",
                    "包围盒 / 体积 / 质量估算（真实 B-rep 或网格实测 + 密度区间）",
                    "工程规则知识库机检摘要（通过 / 警告 / 严重 / 缺输入）",
                    "可选成本参考（参数化估算，非报价）与解析应力参考（一阶梁理论，非 3D FEA）",
                    "变更记录与局限性声明",
                ],
                "inputs": ["part_spec | spec_fixture | step_path | stl_path | fixture | measurement"],
            },
            {
                "id": "dfm_advice",
                "title": "加工建议（Machining & DFM Advice，Markdown + JSON）",
                "endpoint": f"POST {ROUTER_PREFIX}/dfm-advice",
                "media_type": "text/markdown + application/json",
                "features": [
                    "结合材料、工艺（FDM / CNC / 钣金）与真实几何特征（壁厚、孔径、深径比、圆角、配合）",
                    "联动 ais/engineering/knowledge_base.py 机检，触发规则 + 缺输入规则如实列出",
                    "装夹/摆放方向、刀具/喷嘴与层高参考、关键风险与改进建议、检验要点",
                    "每条建议标注「离线经验参考值，实际以车间工艺卡/试件为准」",
                ],
                "inputs": ["process", "material_id", "part_spec | spec_fixture | step_path | stl_path | fixture | measurement | metrics"],
                "processes": list(DFM_PROCESSES),
            },
        ],
        "constants": {
            "section_axes": list(AXES),
            "hatch_angle_deg": 45.0,
            "hatch_spacing_sheet_mm": 2.0,
            "views": list(VIEW_NAMES),
            "pages_mm": {k: list(v) for k, v in PAGE_SIZES_MM.items()},
            "processes": list(DFM_PROCESSES),
            "process_labels": dict(PROCESS_LABELS),
        },
        "disclaimers": {
            "dfm": DFM_DISCLAIMER,
            "knowledge_base": KB_DISCLAIMER,
            "cost": COST_DISCLAIMER,
            "stress": ANALYTICAL_DISCLAIMER,
        },
    }


# --------------------------------------------------------------------------- #
# 端点实现
# --------------------------------------------------------------------------- #
def _resolve_single_step_source(payload: Any, request: Request) -> tuple[str, str, Path | None, str]:
    """Resolve step_path | fixture (exactly one). Returns (step_path, label, cleanup_dir, stem)."""
    has_step = payload.step_path is not None
    has_fx = payload.fixture is not None
    if not has_step and not has_fx:
        raise DocsGenError("MISSING_GEOMETRY_INPUT", "请提供 step_path 或 fixture 之一")
    if has_step and has_fx:
        raise DocsGenError("INVALID_REQUEST", "step_path 与 fixture 只能提供其一")
    if has_step:
        p = _resolve_geometry_path(request, payload.step_path, "step_path", _STEP_SUFFIXES)
        return str(p), f"step:{p.name}", None, p.stem
    step_path, tmp = _build_fixture_step(request, payload.fixture)
    return step_path, f"fixture:{payload.fixture}", tmp, f"fixture_{payload.fixture}"


def _svg_response(result: dict[str, Any], filename: str) -> Response:
    return Response(
        content=result["svg"].encode("utf-8"),
        media_type="image/svg+xml",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-AIS-Docs-Module": str(result.get("module", "")),
            "X-AIS-Docs-Sha256": str(result.get("svg_sha256", "")),
            "X-Content-Type-Options": "nosniff",
        },
    )


def _md_response(result: dict[str, Any], filename: str) -> Response:
    return Response(
        content=result["markdown"].encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-AIS-Docs-Module": str(result.get("module", "")),
            "X-AIS-Docs-Sha256": str(result.get("markdown_sha256", "")),
            "X-Content-Type-Options": "nosniff",
        },
    )


def build_docs_gen_router() -> APIRouter:
    api = APIRouter(prefix="/api/v2", tags=["docs-gen"])

    @api.get("/docs/capabilities")
    def capabilities_endpoint() -> JSONResponse:
        return JSONResponse(status_code=200, content=docs_capabilities())

    @api.post("/docs/section-view")
    def section_view_endpoint(payload: SectionViewIn, request: Request, download: bool = False) -> Response:
        cleanup: Path | None = None
        try:
            step_path, _label, cleanup, stem = _resolve_single_step_source(payload, request)
            result = generate_section_view_svg(
                step_path,
                axis=payload.axis,
                offset_mm=payload.offset_mm,
                part_name=payload.part_name,
                material_id=payload.material_id,
                scale=payload.scale,
                page=payload.page,
                date=payload.date,
                section_label=payload.section_label,
            )
            result["source"] = {"kind": "fixture" if payload.fixture else "step_path"}
            if payload.download or download:
                fname = _download_filename(f"{stem}-section-{result['section']['axis']}", ".svg")
                return _svg_response(result, fname)
            return JSONResponse(status_code=200, content=result)
        except DocsGenError as exc:
            return _from_docsgen(exc)
        except Exception as exc:  # noqa: BLE001 - 不回显可能含路径的异常文本
            return _error(500, "DOCS_ERROR", type(exc).__name__)
        finally:
            if cleanup is not None:
                shutil.rmtree(cleanup, ignore_errors=True)

    @api.post("/docs/detail-view")
    def detail_view_endpoint(payload: DetailViewIn, request: Request, download: bool = False) -> Response:
        cleanup: Path | None = None
        try:
            step_path, _label, cleanup, stem = _resolve_single_step_source(payload, request)
            result = generate_detail_view_svg(
                step_path,
                radius_mm=payload.radius_mm,
                center=payload.center,
                magnification=payload.magnification,
                label=payload.label,
                view=payload.view,
                section_axis=payload.section_axis,
                section_offset_mm=payload.section_offset_mm,
                include_hidden=payload.include_hidden,
                part_name=payload.part_name,
                page=payload.page,
                date=payload.date,
            )
            result["source"] = {"kind": "fixture" if payload.fixture else "step_path"}
            if payload.download or download:
                fname = _download_filename(f"{stem}-detail-{result['detail']['label']}", ".svg")
                return _svg_response(result, fname)
            return JSONResponse(status_code=200, content=result)
        except DocsGenError as exc:
            return _from_docsgen(exc)
        except Exception as exc:  # noqa: BLE001
            return _error(500, "DOCS_ERROR", type(exc).__name__)
        finally:
            if cleanup is not None:
                shutil.rmtree(cleanup, ignore_errors=True)

    @api.post("/docs/assembly-guide")
    def assembly_guide_endpoint(payload: AssemblyGuideIn, request: Request, download: bool = False) -> Response:
        try:
            if payload.parts is None:
                raise DocsGenError("EMPTY_PARTS", "parts is required and must be a non-empty list")
            parts: list[dict[str, Any]] = []
            for i, raw in enumerate(payload.parts):
                item = dict(raw)
                for key, suffixes in (("step_path", _STEP_SUFFIXES), ("stl_path", _STL_SUFFIXES)):
                    if item.get(key) is not None:
                        p = _resolve_geometry_path(request, item[key], f"parts[{i}].{key}", suffixes)
                        item[key] = str(p)
                parts.append(item)
            result = generate_assembly_guide(
                parts,
                assembly_name=payload.assembly_name,
                tolerance_stack=payload.tolerance_stack,
                date=payload.date,
                sandbox_config=getattr(request.app.state, "sandbox_config", None),
            )
            if payload.download or download:
                stem = _download_filename(result["assembly_name"], "-assembly-guide.md")
                return _md_response(result, stem)
            return JSONResponse(status_code=200, content=result)
        except DocsGenError as exc:
            return _from_docsgen(exc)
        except Exception as exc:  # noqa: BLE001
            return _error(500, "DOCS_ERROR", type(exc).__name__)

    @api.post("/docs/design-report")
    def design_report_endpoint(payload: DesignReportIn, request: Request, download: bool = False) -> Response:
        cleanup: Path | None = None
        try:
            step_path: str | None = None
            stl_path: str | None = None
            sources = sum(
                int(x is not None)
                for x in (payload.step_path, payload.stl_path, payload.fixture, payload.measurement)
            )
            if sources > 1:
                raise DocsGenError("INVALID_REQUEST", "step_path / stl_path / fixture / measurement 只能提供其一")
            if payload.step_path is not None:
                p = _resolve_geometry_path(request, payload.step_path, "step_path", _STEP_SUFFIXES)
                step_path = str(p)
            if payload.stl_path is not None:
                p = _resolve_geometry_path(request, payload.stl_path, "stl_path", _STL_SUFFIXES)
                stl_path = str(p)
            if payload.fixture is not None:
                step_path, cleanup = _build_fixture_step(request, payload.fixture)

            spec = payload.part_spec
            if payload.spec_fixture is not None:
                if spec is not None:
                    raise DocsGenError("INVALID_REQUEST", "part_spec 与 spec_fixture 只能提供其一")
                spec = _load_spec_fixture(payload.spec_fixture)

            part_name = payload.part_name
            if not part_name:
                if isinstance(spec, dict):
                    part_name = str(spec.get("title") or "").strip() or None
                if not part_name and payload.fixture:
                    part_name = f"fixture_{payload.fixture}"
            result = generate_design_report(
                part_name=part_name or "",
                part_spec=spec,
                step_path=step_path,
                stl_path=stl_path,
                measurement=payload.measurement,
                material_id=payload.material_id,
                process=payload.process,
                include_cost=payload.include_cost,
                cost_quantity=payload.cost_quantity,
                load_case=payload.load_case,
                design_intent=payload.design_intent,
                revisions=payload.revisions,
                drawing_number=payload.drawing_number,
                date=payload.date,
            )
            result["source"] = {
                "kind": "fixture" if payload.fixture else ("step_path" if step_path else ("stl_path" if stl_path else ("measurement" if payload.measurement else "spec_only")))
            }
            if payload.download or download:
                stem = _download_filename(result["part_name"], "-design-report.md")
                return _md_response(result, stem)
            return JSONResponse(status_code=200, content=result)
        except DocsGenError as exc:
            return _from_docsgen(exc)
        except Exception as exc:  # noqa: BLE001
            return _error(500, "DOCS_ERROR", type(exc).__name__)
        finally:
            if cleanup is not None:
                shutil.rmtree(cleanup, ignore_errors=True)

    @api.post("/docs/dfm-advice")
    def dfm_advice_endpoint(payload: DfmAdviceIn, request: Request, download: str | None = None) -> Response:
        cleanup: Path | None = None
        try:
            dl = download if download is not None else payload.download
            if dl is not None and dl not in ("markdown", "json"):
                raise DocsGenError("INVALID_REQUEST", "download must be 'markdown' or 'json'")
            step_path: str | None = None
            stl_path: str | None = None
            if payload.step_path is not None and payload.stl_path is not None:
                raise DocsGenError("INVALID_REQUEST", "step_path 与 stl_path 只能提供其一")
            if (payload.step_path is not None or payload.stl_path is not None) and payload.fixture is not None:
                raise DocsGenError("INVALID_REQUEST", "step_path / stl_path 与 fixture 只能提供其一")
            if payload.step_path is not None:
                p = _resolve_geometry_path(request, payload.step_path, "step_path", _STEP_SUFFIXES)
                step_path = str(p)
            if payload.stl_path is not None:
                p = _resolve_geometry_path(request, payload.stl_path, "stl_path", _STL_SUFFIXES)
                stl_path = str(p)
            if payload.fixture is not None:
                step_path, cleanup = _build_fixture_step(request, payload.fixture)
            spec = payload.part_spec
            if payload.spec_fixture is not None:
                if spec is not None:
                    raise DocsGenError("INVALID_REQUEST", "part_spec 与 spec_fixture 只能提供其一")
                spec = _load_spec_fixture(payload.spec_fixture)
            if not payload.process:
                raise DocsGenError("INVALID_PROCESS", f"process is required; allowed: {list(DFM_PROCESSES)}", field="process")
            if not payload.material_id:
                raise DocsGenError("UNKNOWN_MATERIAL", "material_id is required", field="material_id")
            result = generate_dfm_advice(
                process=payload.process,
                material_id=payload.material_id,
                part_name=payload.part_name,
                part_spec=spec,
                step_path=step_path,
                stl_path=stl_path,
                measurement=payload.measurement,
                extra_metrics=payload.metrics,
                date=payload.date,
            )
            result["source"] = {
                "kind": "fixture" if payload.fixture else ("step_path" if step_path else ("stl_path" if stl_path else ("measurement" if payload.measurement else "spec_or_metrics")))
            }
            if dl == "markdown":
                stem = _download_filename(result["part_name"], "-dfm-advice.md")
                return _md_response(result, stem)
            if dl == "json":
                stem = _download_filename(result["part_name"], "-dfm-advice.json")
                return Response(
                    content=result["json"].encode("utf-8"),
                    media_type="application/json",
                    headers={
                        "Content-Disposition": f'attachment; filename="{stem}"',
                        "X-AIS-Docs-Module": str(result.get("module", "")),
                        "X-AIS-Docs-Sha256": str(result.get("json_sha256", "")),
                        "X-Content-Type-Options": "nosniff",
                    },
                )
            return JSONResponse(status_code=200, content=result)
        except DocsGenError as exc:
            return _from_docsgen(exc)
        except Exception as exc:  # noqa: BLE001
            return _error(500, "DOCS_ERROR", type(exc).__name__)
        finally:
            if cleanup is not None:
                shutil.rmtree(cleanup, ignore_errors=True)

    return api


__all__ = [
    "ALLOWED_ROOTS_ENV",
    "MOUNTED_IN_SERVER",
    "MODULE_NAME",
    "ROUTER_PREFIX",
    "docs_capabilities",
    "build_docs_gen_router",
]
