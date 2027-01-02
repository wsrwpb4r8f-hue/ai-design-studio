"""C4 只读能力与契约 API：网格体检 + 高置信度基本体拟合（原型）。

**本模块在 C4 阶段不挂载进 ``ais/server.py``**（相对基线 `ais/server.py` 0 字节改动，避免与
C1/C2 的路由挂载点冲突，也方便神里绫华先审调研报告与算法实测再决定是否进主线）。

路由（前缀 ``/api/v2/reverse``，只读、零外呼、零密钥、零落盘、零付费 API）::

    GET  /api/v2/reverse/capabilities
         诚实能力清单：哪些可用（网格体检、box/cylinder 高置信拟合原型、拟合成功后的
         B-rep STEP 导出回读），哪些**不可用**（image→3D 未安装任何本地模型、自由曲面
         逆向不支持、不调用付费 3D 服务），以及全部门禁阈值与限制。

    POST /api/v2/reverse/analyze
         请求体 JSON::

             {
               "filename": "part.stl",            # 必填：.stl / .obj / .3mf
               "mesh_base64": "<base64 bytes>",    # 必填：三角网格文件字节
               "include_step": false,              # 可选：拟合被接受时导出 B-rep STEP 并回读
               "return_step_base64": false         # 可选：随响应返回 STEP 字节（base64）
             }

         返回 ``{"ok": true, "module": "reverse_mesh_to_cad", "result": {analysis, step}}``：
         ``analysis.health`` 为网格体检；``analysis.fit`` 为拟合结论（``status="fitted"`` /
         ``"unsupported"``，后者给出机器可读 ``reason`` 与逐候选失败原因
         ``candidate_diagnostics``）。

错误信封统一为 ``{"ok": false, "module": "reverse_mesh_to_cad", "error": {"code","message",...}}``。
审阅通过后挂载方式（C4 不执行）::

    from ais.api_reverse import build_reverse_router
    app.include_router(build_reverse_router())
"""

from __future__ import annotations

import base64
import binascii
from typing import Any, Mapping

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ais.reverse import mesh_to_cad as m2c
from ais.reverse.mesh_to_cad import (
    MAX_MESH_BYTES,
    MODULE_NAME,
    SCHEMA_VERSION,
    MeshReverseError,
    analyze_mesh_bytes,
    export_fitted_step,
)

ROUTER_PREFIX = "/api/v2/reverse"
MOUNTED_IN_SERVER = False
_MAX_BASE64_CHARS = ((MAX_MESH_BYTES + 2) // 3) * 4 + 16
MAX_FILENAME_LEN = 120

_HONESTY_NOTES = [
    "只对高置信度的纯长方体（box）或纯圆柱（cylinder）给出解析拟合；带孔、圆角、L 形、多半径同轴等复杂零件诚实返回 status=unsupported。",
    "unsupported 的网格绝不导出 STEP、绝不伪造拟合参数；每个候选的失败原因与实测指标都保留在 candidate_diagnostics 中。",
    "C4 不安装任何 image-to-3D 模型（TripoSR / InstantMesh / TRELLIS / Hunyuan3D / SF3D 等），也不调用任何付费 3D API；image_to_mesh 能力固定为 unavailable / not_executed。",
    "拟合误差是相对输入三角网格的误差，不是相对原始设计意图或公差带的误差；STL 离散化本身会带来弦高误差。",
]

_LIMITS = [
    "仅接受 .stl / .obj / .3mf 三角网格；STEP/IGES 等 B-rep 输入不在本接口范围。",
    f"单文件上限 {MAX_MESH_BYTES} 字节；三角面上限 {m2c.MAX_TRIANGLES} 面。",
    "不读取服务器任意本地路径：HTTP 接口只处理上传字节，测试与库层才可用文件路径函数。",
]


def _probe_step_backend() -> dict[str, Any]:
    """只读探测 build123d/OCCT 是否可用（不安装、不外呼）。"""
    try:
        import build123d as bd  # type: ignore

        version = getattr(bd, "__version__", None)
        return {
            "available": True,
            "backend": "build123d",
            "version": str(version) if version is not None else None,
            "reasons": [],
        }
    except Exception:
        return {
            "available": False,
            "backend": None,
            "version": None,
            "reasons": ["build123d_not_importable"],
        }


def reverse_capabilities_document() -> dict[str, Any]:
    """返回诚实能力清单（纯 Python，无副作用、无网络）。"""
    backend = _probe_step_backend()
    return {
        "schema_version": SCHEMA_VERSION,
        "module": MODULE_NAME,
        "router_prefix": ROUTER_PREFIX,
        "mounted_in_server": MOUNTED_IN_SERVER,
        "mount_status": "not_mounted_by_c4_awaiting_review",
        "read_only": True,
        "outbound_network": False,
        "paid_api_used": False,
        "installs_packages": False,
        "supported_input_formats": [s.lstrip(".") for s in m2c.SUPPORTED_MESH_SUFFIXES],
        "max_mesh_bytes": MAX_MESH_BYTES,
        "max_triangles": m2c.MAX_TRIANGLES,
        "operations": {
            "mesh_health_check": {
                "status": "available",
                "description": "watertight / boundary 边 / 非流形边 / 绕序不一致边 / 连通分量 / 表面积 / 体积 / 包围盒 / 主惯性轴对齐",
            },
            "primitive_fit": {
                "status": "prototype_available",
                "fit_types": ["box", "cylinder"],
                "thresholds": m2c._default_thresholds(),
                "unsupported_status": "unsupported",
                "unsupported_reason_freeform": "freeform_or_insufficient_confidence",
                "topology_rejection_reasons": [
                    "mesh_too_few_faces",
                    "mesh_non_manifold",
                    "mesh_not_watertight",
                    "mesh_invalid_volume",
                    "multiple_components",
                ],
            },
            "mesh_to_brep_step": {
                "status": "available_for_fitted_primitives_only" if backend["available"] else "unavailable",
                "backend": backend,
                "reasons": [] if backend["available"] else ["build123d_not_importable"],
                "description": "仅当 fit.status=fitted 时用 build123d 重建参数化 B-rep 并 export_step，再 import_step 回读对比体积/包围盒误差",
            },
            "image_to_mesh": {
                "status": "unavailable",
                "executed": False,
                "reasons": ["no_local_image_to_3d_model_installed"],
                "models_installed": [],
                "models_evaluated_in_report": [
                    "TripoSR",
                    "InstantMesh",
                    "TRELLIS",
                    "Hunyuan3D-2",
                    "SF3D",
                ],
                "note": "C4 只做调研与网格逆向原型，不安装 PyTorch/TripoSR/TRELLIS/Hunyuan3D/SF3D，也不调用任何付费 3D API；详见 docs/C4_IMG2MESH_AND_MESH2CAD_REPORT.md",
            },
            "freeform_mesh_to_brep": {
                "status": "unsupported",
                "reasons": ["no_robust_freeform_reverse_engineering_implemented"],
                "note": "自由曲面 / 薄壁 / 低置信度网格不拟合、不导出 STEP",
            },
        },
        "endpoints": [
            {
                "method": "GET",
                "path": f"{ROUTER_PREFIX}/capabilities",
                "description": "本能力清单（只读）",
            },
            {
                "method": "POST",
                "path": f"{ROUTER_PREFIX}/analyze",
                "description": "上传三角网格字节 → 体检 + 基本体拟合；可选导出并回读 B-rep STEP",
            },
        ],
        "honesty_notes": list(_HONESTY_NOTES),
        "limits": list(_LIMITS),
    }


def reverse_analyze_bytes(
    raw: bytes | bytearray | memoryview,
    filename: str,
    *,
    include_step: bool = False,
    return_step_base64: bool = False,
    max_bytes: int = MAX_MESH_BYTES,
) -> dict[str, Any]:
    """纯 Python 入口：字节流 → 分析结果（结构同 HTTP ``result``）。

    若 ``include_step=True`` 且拟合被接受，则导出 B-rep STEP 并回读；若拟合未被接受，
    结构化抛出 ``MeshReverseError("FIT_NOT_ACCEPTED", ...)``（绝不导出假 STEP）。
    """
    analysis = analyze_mesh_bytes(raw, filename, max_bytes=max_bytes)
    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "module": MODULE_NAME,
        "read_only": True,
        "analysis": analysis,
    }
    if include_step:
        fit = analysis["fit"]
        if fit.get("status") != "fitted":
            raise MeshReverseError(
                "FIT_NOT_ACCEPTED",
                "refusing to export STEP: mesh fit is not accepted (status is not 'fitted')",
                status_code=422,
                fit_status=fit.get("status"),
                fit_type=fit.get("fit_type"),
                reason=fit.get("reason"),
            )
        step = export_fitted_step(fit)
        step_section: dict[str, Any] = {
            "exported": True,
            "metrics": step["metrics"],
        }
        if return_step_base64:
            step_section["step_base64"] = base64.b64encode(step["step_bytes"]).decode("ascii")
        result["step"] = step_section
    else:
        result["step"] = {"exported": False, "reason": "include_step_not_requested"}
    return result


# --------------------------------------------------------------------------- #
# HTTP 层
# --------------------------------------------------------------------------- #
class ReverseAnalyzeIn(BaseModel):
    filename: str = Field(min_length=1, max_length=MAX_FILENAME_LEN)
    mesh_base64: str = Field(min_length=1, max_length=_MAX_BASE64_CHARS)
    include_step: bool = False
    return_step_base64: bool = False


def _error(exc: MeshReverseError) -> JSONResponse:
    return JSONResponse(
        status_code=int(exc.status_code),
        content={"ok": False, "module": MODULE_NAME, "error": exc.to_dict()},
    )


def _success(payload: Mapping[str, Any], status_code: int = 200) -> JSONResponse:
    body: dict[str, Any] = {"ok": True, "module": MODULE_NAME}
    body.update(dict(payload))
    return JSONResponse(status_code=int(status_code), content=body)


def _decode_base64(text: str) -> bytes:
    cleaned = "".join(str(text).split())
    if len(cleaned) > _MAX_BASE64_CHARS:
        raise MeshReverseError(
            "FILE_TOO_LARGE",
            "base64 payload exceeds upload limit",
            status_code=413,
            limit_bytes=MAX_MESH_BYTES,
        )
    try:
        return base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError):
        raise MeshReverseError(
            "INVALID_BASE64", "mesh_base64 is not valid standard base64", status_code=400
        ) from None


def build_reverse_router() -> APIRouter:
    """构造只读路由（C4 未挂载到 ``ais.server.create_app``）。"""
    api = APIRouter(prefix=ROUTER_PREFIX, tags=["reverse"])

    @api.get("/capabilities")
    def get_capabilities() -> JSONResponse:
        return _success(reverse_capabilities_document())

    @api.post("/analyze")
    def post_analyze(payload: ReverseAnalyzeIn) -> JSONResponse:
        try:
            raw = _decode_base64(payload.mesh_base64)
            result = reverse_analyze_bytes(
                raw,
                payload.filename,
                include_step=bool(payload.include_step),
                return_step_base64=bool(payload.return_step_base64),
            )
        except MeshReverseError as exc:
            return _error(exc)
        return _success({"result": result})

    return api


__all__ = [
    "MOUNTED_IN_SERVER",
    "MODULE_NAME",
    "ROUTER_PREFIX",
    "ReverseAnalyzeIn",
    "build_reverse_router",
    "reverse_analyze_bytes",
    "reverse_capabilities_document",
]
