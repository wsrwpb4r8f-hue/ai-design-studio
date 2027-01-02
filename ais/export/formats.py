"""C2 文件格式补齐：导出格式注册表与真实可用性探测。

为 ``GET /api/v2/export/formats`` 提供**真实探测**（只读 import / 后端实例化，不写文件、
不外呼）的格式清单：

  ========  ==================  ===========================================================
  format    状态                说明
  ========  ==================  ===========================================================
  step      available           管线沙箱真建产物（POST /api/projects/.../build），非本模块直出
  stl       available           管线沙箱真建产物，非本模块直出
  glb       available           POST /api/v2/export/glb（选项 B 第二棒，既有）
  obj       available / 不可用   POST /api/v2/export/obj（Wavefront OBJ，真三角网格）
  3mf       available / 不可用   POST /api/v2/export/3mf（3MF Core 最小标准包）
  iges      available / 不可用   POST /api/v2/export/iges（OCCT IGES B-rep，后端不可用则拒）
  dxf       available / 不可用   POST /api/v2/export/dxf（ASCII DXF R12，OCCT HLR 投影）
  dwg       **unavailable**      DWG 为 Autodesk 专有二进制格式，仓内无开源写出器 →
                                 ``reasons=["dwg_proprietary_format_no_open_writer"]``；
                                 **绝不以 DXF 冒充 DWG**，POST /api/v2/export/dwg 诚实拒收
  ========  ==================  ===========================================================

每个可用格式条目带 ``limits``（诚实边界）与 ``reasons``（不可用原因列表，可用时为空）。
"""

from __future__ import annotations

import copy
from typing import Any

from ais.export.dxf import (
    CIRCLE_SEGMENTS_ARC,
    CIRCLE_SEGMENTS_FULL,
    DXF_EXTENSION,
    DXF_MEDIA_TYPE,
    DXF_VERSION,
    OTHER_CURVE_SEGMENTS,
    probe_dxf_backend,
)
from ais.export.geometry_io import GENERATOR
from ais.export.glb import GLB_MEDIA_TYPE
from ais.export.iges import (
    IGES_DEFAULT_EXTENSION,
    IGES_EXTENSIONS,
    IGES_MEDIA_TYPE,
    probe_iges_backend,
)
from ais.export.obj import MTL_EXTENSION, OBJ_EXTENSION, OBJ_MEDIA_TYPE
from ais.export.threemf import THREEMF_CORE_NS, THREEMF_EXTENSION, THREEMF_MEDIA_TYPE

MODULE_NAME = "export_formats"

#: 对外列出的全部格式（顺序稳定）。
EXPORT_FORMAT_ORDER = ("step", "stl", "glb", "obj", "3mf", "iges", "dxf", "dwg")

#: 本模块真正提供 POST 导出端点的格式（glb 为既有端点）。
C2_EXPORT_FORMATS = ("obj", "3mf", "iges", "dxf")

#: 诚实不可用格式：DWG 专有二进制，无开源写出器；DXF 与 DWG 是不同格式，绝不冒充。
DWG_UNAVAILABLE_REASONS = ("dwg_proprietary_format_no_open_writer",)

STEP_MEDIA_TYPE = "model/step"
STL_MEDIA_TYPE = "model/stl"
DWG_MEDIA_TYPE = "image/vnd.dwg"


def _missing_modules(mods: tuple[str, ...]) -> list[str]:
    reasons: list[str] = []
    for mod in mods:
        try:
            __import__(mod)
        except Exception:  # noqa: BLE001 - 缺失即诚实标记
            reasons.append(f"{mod}_unavailable")
    return reasons


def _entry(
    fmt: str,
    *,
    available: bool,
    media_type: str | None,
    extensions: list[str],
    endpoint: str | None,
    source_formats: list[str],
    reasons: list[str] | None = None,
    limits: list[str] | None = None,
    note: str = "",
) -> dict[str, Any]:
    return {
        "format": fmt,
        "available": bool(available),
        "status": "available" if available else "unavailable",
        "media_type": media_type,
        "extensions": list(extensions),
        "endpoint": endpoint,
        "source_formats": list(source_formats),
        "reasons": list(reasons or []),
        "limits": list(limits or []),
        "note": note,
    }


def probe_export_formats() -> dict[str, Any]:
    """真实探测所有格式的可用状态，返回稳定 JSON 文档（order = EXPORT_FORMAT_ORDER）。"""
    mesh_reasons = _missing_modules(("numpy", "trimesh", "build123d"))
    glb_reasons = list(mesh_reasons)
    obj_reasons = list(mesh_reasons)
    threemf_reasons = list(mesh_reasons)

    iges_probe = probe_iges_backend()
    iges_reasons = list(iges_probe["reasons"])
    dxf_probe = probe_dxf_backend()
    dxf_reasons = list(dxf_probe["reasons"])

    step_reasons = _missing_modules(("build123d",))
    stl_reasons = _missing_modules(("trimesh",))

    entries: dict[str, dict[str, Any]] = {
        "step": _entry(
            "step",
            available=not step_reasons,
            media_type=STEP_MEDIA_TYPE,
            extensions=[".step", ".stp"],
            endpoint=None,
            source_formats=["step"],
            reasons=step_reasons,
            limits=[
                "STEP 是管线沙箱真建产物（POST /api/projects/.../build），不是本导出模块直出",
                "下载路径：GET /api/projects/{pid}/versions/{version}/artifacts/step",
                "单位由 build123d 导出为 mm",
            ],
            note="AP214/ISO-10303-21 B-rep，由沙箱内 build123d 生成；既有能力。",
        ),
        "stl": _entry(
            "stl",
            available=not stl_reasons,
            media_type=STL_MEDIA_TYPE,
            extensions=[".stl"],
            endpoint=None,
            source_formats=["stl"],
            reasons=stl_reasons,
            limits=[
                "STL 是管线沙箱真建产物，不是本导出模块直出",
                "下载路径：GET /api/projects/{pid}/versions/{version}/artifacts/stl",
                "STL 无单位元数据（按 CAD 惯例视为 mm）；三角网格内接曲面",
            ],
            note="三角网格，由沙箱内 build123d 生成；既有能力。",
        ),
        "glb": _entry(
            "glb",
            available=not glb_reasons,
            media_type=GLB_MEDIA_TYPE,
            extensions=[".glb"],
            endpoint="POST /api/v2/export/glb",
            source_formats=["step", "stl"],
            reasons=glb_reasons,
            limits=[
                "glTF 2.0 Binary；默认 unit_scale=0.001（mm→m），up_axis='Z' 默认保持 CAD Z-up",
                "平面法线（每三角面硬边），无贴图/UV",
            ],
            note="选项 B 第二棒既有端点（ais/api_export.py），本次零改动。",
        ),
        "obj": _entry(
            "obj",
            available=not obj_reasons,
            media_type=OBJ_MEDIA_TYPE,
            extensions=[OBJ_EXTENSION],
            endpoint="POST /api/v2/export/obj",
            source_formats=["step", "stl"],
            reasons=obj_reasons,
            limits=[
                "Wavefront OBJ 文本；单位 mm、CAD 右手 Z-up（OBJ 无单位字段，在注释与元数据声明）",
                "逐面平板法线（vn）+ 硬边；无 UV/贴图",
                "API 返回单文件 .obj（不引用外部 .mtllib）；库层 include_mtl=True 可另生成轻量 .mtl 侧车",
                "闭合性由回读解析器检验（每条无向边被两个面以相反方向共享）",
            ],
            note=f"纯 stdlib 文本写入器；STEP 三角化（默认 0.05 mm / 0.15 rad）或 STL 网格。",
        ),
        "3mf": _entry(
            "3mf",
            available=not threemf_reasons,
            media_type=THREEMF_MEDIA_TYPE,
            extensions=[THREEMF_EXTENSION],
            endpoint="POST /api/v2/export/3mf",
            source_formats=["step", "stl"],
            reasons=threemf_reasons,
            limits=[
                "3MF Core 最小标准包（OPC zip：[Content_Types].xml / _rels/.rels / 3D/3dmodel.model）",
                "单位固定 millimeter；单网格对象，无多对象/组件/装配",
                "不写材质/颜色/纹理（Materials & Properties 扩展未实现），不写 beam lattice/slice/production 扩展",
                "zip 条目时间戳固定为 2027-01-01T00:00:00 以保证字节确定性（非真实生成时刻）",
            ],
            note=f"纯 stdlib zipfile + XML 写出；Core 命名空间 {THREEMF_CORE_NS}。",
        ),
        "iges": _entry(
            "iges",
            available=bool(iges_probe["available"]),
            media_type=IGES_MEDIA_TYPE,
            extensions=list(IGES_EXTENSIONS),
            endpoint="POST /api/v2/export/iges",
            source_formats=["step"],
            reasons=iges_reasons,
            limits=[
                "OCCT IGESControl_Writer，MM 单位，BRep 模式（mode=1，MSBO 186 实体 + 510 面 + 190 平面 / 192 圆柱面 / 110 直线 / 100 圆弧等解析几何实体，非 106 网格）",
                "只写几何：无 PMI / 颜色 / 图层 / 装配结构",
                "只支持 STEP B-rep 源；STL 网格不能反推 B-rep，明确拒绝（422 UNSUPPORTED_FORMAT）",
                "G 段日期时间字段等长规范化为 20270101.000000 以保证字节确定性",
                "IGES 5.3 传统交换格式，文件体积显著大于 STEP",
            ],
            note=(
                f"后端：{iges_probe['backend']}" if iges_probe["available"]
                else "本机 OCCT IGES 后端不可用，诚实标记 unavailable（绝不写假文件）"
            ),
        ),
        "dxf": _entry(
            "dxf",
            available=bool(dxf_probe["available"]),
            media_type=DXF_MEDIA_TYPE,
            extensions=[DXF_EXTENSION],
            endpoint="POST /api/v2/export/dxf",
            source_formats=["step"],
            reasons=dxf_reasons,
            limits=[
                f"ASCII DXF R12（{DXF_VERSION}）子集：仅 LINE 实体（图层 VISIBLE / HIDDEN）",
                "投影为 OCCT HLRBRep 真实消隐投影（view: top/front/right/iso，默认 top）",
                f"直线边精确；圆/弧按弦离散（整圆 {CIRCLE_SEGMENTS_FULL} 段、圆弧 {CIRCLE_SEGMENTS_ARC} 段、其它曲线 {OTHER_CURVE_SEGMENTS} 段）",
                "不写尺寸标注/文字/填充/块；R12 无 $INSUNITS 头变量（单位 mm 在元数据声明）",
                "只支持 STEP B-rep 源；STL 明确拒绝（422 UNSUPPORTED_FORMAT）",
            ],
            note=(
                f"后端：{dxf_probe['backend']}" if dxf_probe["available"]
                else "本机 HLR 投影后端不可用，诚实标记 unavailable（绝不写假文件）"
            ),
        ),
        "dwg": _entry(
            "dwg",
            available=False,
            media_type=DWG_MEDIA_TYPE,
            extensions=[".dwg"],
            endpoint=None,
            source_formats=[],
            reasons=list(DWG_UNAVAILABLE_REASONS),
            limits=[
                "DWG 是 Autodesk 专有二进制格式；仓内零新依赖约束下没有可用的开源写出器",
                "**绝不以 DXF 冒充 DWG**：DXF R12（POST /api/v2/export/dxf）是独立格式，不写成 .dwg",
                "POST /api/v2/export/dwg 被调用时诚实拒收（501 FORMAT_UNAVAILABLE）",
            ],
            note="诚实不可用：需要专有 SDK/转换器（如 ODA File Converter）时须先由用户批准引入外部依赖。",
        ),
    }

    formats = [copy.deepcopy(entries[name]) for name in EXPORT_FORMAT_ORDER]
    available_count = sum(1 for f in formats if f["available"])
    return {
        "ok": True,
        "module": MODULE_NAME,
        "generator": GENERATOR,
        "count": len(formats),
        "available_count": available_count,
        "unavailable_count": len(formats) - available_count,
        "formats": formats,
        "format_index": {f["format"]: {k: f[k] for k in ("available", "status", "media_type", "extensions", "endpoint", "reasons")} for f in formats},
        "honesty": (
            "available/status 为本次请求实时探测（只读 import/后端实例化，不写文件、不外呼）；"
            "unavailable 的格式 reasons[] 给出机器可读原因，绝不以其它格式冒充。"
        ),
    }


__all__ = [
    "C2_EXPORT_FORMATS",
    "DWG_UNAVAILABLE_REASONS",
    "EXPORT_FORMAT_ORDER",
    "MODULE_NAME",
    "probe_export_formats",
]
