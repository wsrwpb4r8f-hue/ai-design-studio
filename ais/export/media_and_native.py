"""D3 导出补齐：媒体格式（SVG / PNG / JPG / PDF）+ MP4 诚实状态 + 原生工程文件（SCAD / FCMacro / Blender py）。

设计原则（与 C2 同口径）：**逐项真导出、独立回读核验、绝不冒充**。

  ==========  ============  ================================================================
  format      kind          本模块真实能力
  ==========  ============  ================================================================
  svg         binary        复用受保护模块 ``ais.assembly.drawing_svg.generate_drawing_svg``
                            （真实 B-rep HLR 投影三视图 + 尺寸标注 + 标题栏），输出后 XML 回读校验
  png         binary        真实软件光栅：STEP 三角化 / STL 网格 → numpy z-buffer 逐面光栅化
                            + Lambert/Blinn-Phong 着色 → Pillow PNG 编码 → Pillow 回读 + 像素方差核验
  jpg         binary        同一真实光栅 → Pillow JPEG（RGB，quality 可调，有损压缩并在元数据写明）
  pdf         binary        reportlab 真 PDF（A4 横向，可提取文字 + 嵌入真实 PNG 光栅图），
                            ``%PDF-`` / ``%%EOF`` / 页数 / MediaBox / 文本回读校验（pypdf 可选）
  mp4         binary        **诚实不可用**：本机无 Blender 渲染器（blender_not_found）且本模块
                            不产出占位/静音视频 → ``available=false``，POST 返回 503
  scad        source_script 复用 C5 词法白名单校验过的 OpenSCAD 参数化脚本（单位 mm），
                            语法闭合校验；本机无 ``openscad`` CLI → ``cli_verified=false``
  fcmacro     source_script 确定性 FreeCAD ``Part`` 参数化宏（``ast.parse`` 通过）；
                            本机无 FreeCAD → ``cli_verified=false``
  fcstd       binary        **诚实不可用**：FreeCAD 未安装（freecad_not_found）→ 503
  blend       binary        **诚实不可用**：Blender 未安装（blender_not_found）→ 503
  blender_py  source_script 复用 ``ais.render.blender_export`` 生成确定性 Blender 工程包
                            （``render_scene.py`` 过 ``ast.parse`` + manifest + 真实 GLB 资产）
  ==========  ============  ================================================================

零新依赖（只用仓内既有 build123d / trimesh / numpy + 运行期诚实探测的 Pillow / reportlab /
pypdf），零外部网络调用，零真实密钥，零本机路径。所有 ``available`` 均为本次调用实时探测。
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from ais import __version__
from ais.export.geometry_io import (
    MESH_SOURCE_SUFFIXES,
    ExportFormatError,
    load_mesh_arrays,
)
from ais.export.soft_raster import (
    DEFAULT_AZIMUTH_DEG,
    DEFAULT_BACKGROUND_HEX,
    DEFAULT_ELEVATION_DEG,
    DEFAULT_MATERIAL_HEX,
    RasterError,
    rasterize_mesh,
    validate_camera,
)

MODULE_NAME = "export_d3"
D3_GENERATOR = f"AI Design Studio {__version__} (ais.export.media_and_native)"
D3_EXPORT_ORDER: tuple[str, ...] = (
    "svg",
    "png",
    "jpg",
    "pdf",
    "mp4",
    "scad",
    "fcstd",
    "fcmacro",
    "blend",
    "blender_py",
)
D3_KINDS: dict[str, str] = {
    "svg": "binary",
    "png": "binary",
    "jpg": "binary",
    "pdf": "binary",
    "mp4": "binary",
    "scad": "source_script",
    "fcstd": "binary",
    "fcmacro": "source_script",
    "blend": "binary",
    "blender_py": "source_script",
}
D3_MEDIA_TYPES: dict[str, str] = {
    "svg": "image/svg+xml",
    "png": "image/png",
    "jpg": "image/jpeg",
    "pdf": "application/pdf",
    "mp4": "video/mp4",
    "scad": "text/plain; charset=utf-8",
    "fcstd": "application/octet-stream",
    "fcmacro": "text/x-python; charset=utf-8",
    "blend": "application/octet-stream",
    "blender_py": "application/zip",
}
D3_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "svg": (".svg",),
    "png": (".png",),
    "jpg": (".jpg", ".jpeg"),
    "pdf": (".pdf",),
    "mp4": (".mp4",),
    "scad": (".scad",),
    "fcstd": (".FCStd",),
    "fcmacro": (".FCMacro",),
    "blend": (".blend",),
    "blender_py": (".zip",),
}
D3_ENDPOINTS: dict[str, str] = {
    fmt: f"POST /api/v2/export-d3/{'blender-py' if fmt == 'blender_py' else fmt}" for fmt in D3_EXPORT_ORDER
}

#: 光栅 / 文档的默认参数与硬边界。
DEFAULT_WIDTH = 900
DEFAULT_HEIGHT = 675
MIN_IMAGE_DIM = 64
MAX_IMAGE_DIM = 2048
PDF_DEFAULT_WIDTH = 1200
PDF_DEFAULT_HEIGHT = 900
DEFAULT_JPEG_QUALITY = 90
JPEG_QUALITY_MIN = 1
JPEG_QUALITY_MAX = 95
DEFAULT_SUPERSAMPLE = 2
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"
PDF_MAGIC = b"%PDF-"

JPEG_LOSSY_NOTE = (
    "JPEG 是有损压缩：本文件按 quality={q}（4:2:0 色度抽样, subsampling=2）编码，"
    "像素与原光栅不会逐位一致；需要无损请用 PNG。"
)
PNG_HONESTY_NOTE = (
    "PNG 无损：像素来自真实三角网格的软件光栅（z-buffer 可见性 + Lambert/Blinn-Phong 着色），"
    "不是占位图、不是纯色块。"
)
SVG_HONESTY_NOTE = (
    "SVG 为真实 STEP B-rep 经 OCCT HLR 投影生成的三视图工程图（复用 ais.assembly.drawing_svg），"
    "尺寸来自投影边线包围盒实测。"
)
PDF_HONESTY_NOTE = (
    "PDF 为 reportlab 真实文档：文字可选择/提取，嵌入的图像是本模块真实光栅渲染的 PNG，"
    "不是把纯文本改扩展名。"
)
MP4_HONESTY_NOTE = (
    "绝不产出假 .mp4 / 静音占位视频冒充渲染视频：本机缺少 Blender 渲染器（blender_not_found），"
    "本模块也没有内置视频渲染实现；能力诚实标 available=false，POST 返回 503。"
)

#: 原生脚本格式的诚实边界说明。
SCAD_HONESTY_NOTE = (
    "OpenSCAD .scad 仅为参数化源码（经 C5 词法白名单校验，单位 mm）；本机无 openscad CLI，"
    "未实际编译验证（cli_verified=false）。OpenSCAD 为 GPL-2.0，只允许作为外部 CLI 子进程调用，绝不 import。"
)
FCMACRO_HONESTY_NOTE = (
    "FreeCAD .FCMacro 为参数化 Python 宏源码（通过 ast.parse 语法校验）；本机无 FreeCAD，"
    "未在 FreeCAD 中实际运行验证（cli_verified=false）。"
)
BLENDER_PY_HONESTY_NOTE = (
    "Blender 工程包（.zip）含确定性 bpy 脚本 render_scene.py（通过 ast.parse）、scene_manifest.json、"
    "README_BLENDER.txt 与真实 GLB 资产；仅 dry-run 生成，未执行 Blender 渲染（dry_run=true, executed=false）。"
)


class D3ExportError(ExportFormatError):
    """D3 导出结构化失败（沿用 ``ExportFormatError`` / ``GlbExportError`` 的 code/message/details 口径）。"""


def _wrap_error(exc: Any) -> D3ExportError:
    if isinstance(exc, D3ExportError):
        return exc
    return D3ExportError(exc.code, exc.message, **exc.details)


def _sha256_hex(data: bytes | str) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


@dataclass
class D3ExportResult:
    """一次真导出的结果：字节 + MIME + 扩展名 + 可审计元数据。"""

    fmt: str
    data: bytes
    media_type: str
    extension: str
    filename: str
    metadata: dict[str, Any]

    def headers(self) -> dict[str, str]:
        meta = self.metadata
        out = {
            "X-AIS-Export-Format": self.fmt,
            "X-AIS-Export-Bytes": str(len(self.data)),
            "X-AIS-Export-Sha256": _sha256_hex(self.data),
            "X-AIS-Export-Kind": D3_KINDS[self.fmt],
        }
        if "verified_in_env" in meta:
            out["X-AIS-Export-Verified"] = "true" if meta["verified_in_env"] else "false"
        if meta.get("cli_verified") is not None:
            out["X-AIS-Export-Cli-Verified"] = "true" if meta["cli_verified"] else "false"
        if "width" in meta and "height" in meta:
            out["X-AIS-Export-Image-Px"] = f"{meta['width']}x{meta['height']}"
        if "pages" in meta:
            out["X-AIS-Export-Pages"] = str(meta["pages"])
        if "bbox_mm" in meta:
            out["X-AIS-Export-Bbox-Mm"] = ",".join(f"{float(x):.6g}" for x in meta["bbox_mm"])
        return out


# =========================================================================== #
# 运行环境诚实探测（只读；绝不安装任何东西）
# =========================================================================== #
def _module_version(name: str, attr_candidates: tuple[str, ...] = ("__version__", "Version", "__version")) -> dict[str, Any]:
    try:
        mod = __import__(name)
    except Exception:  # noqa: BLE001 - 缺失即诚实标记
        return {"available": False, "version": None, "reasons": [f"{name.lower()}_unavailable"]}
    version = None
    for attr in attr_candidates:
        val = getattr(mod, attr, None)
        if isinstance(val, str) and val.strip():
            version = val.strip()
            break
    return {"available": True, "version": version, "reasons": []}


def _pillow_available() -> bool:
    try:
        from PIL import Image  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _reportlab_available() -> bool:
    try:
        from reportlab.pdfgen import canvas  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _numpy_available() -> bool:
    try:
        import numpy  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _pypdf_available() -> bool:
    try:
        import pypdf  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _blender_probe() -> dict[str, Any]:
    """包装 ``ais.render.probe.probe_blender``，只暴露 basename 与版本（不外泄本机绝对路径）。"""
    try:
        from ais.render.probe import probe_blender

        status = probe_blender()
        raw = status.to_dict()
        exe = raw.get("executable")
        return {
            "available": bool(raw["available"]),
            "version": raw.get("version"),
            "reasons": list(raw.get("reasons") or []),
            "minimum_supported_version": raw.get("minimum_supported_version"),
            "executable_name": os.path.basename(exe) if isinstance(exe, str) and exe else None,
        }
    except Exception:  # noqa: BLE001 - 探测失败即诚实不可用
        return {
            "available": False,
            "version": None,
            "reasons": ["blender_probe_failed"],
            "minimum_supported_version": "4.2",
            "executable_name": None,
        }


def _openscad_probe() -> dict[str, Any]:
    """包装 ``ais.engines.openscad_adapter.probe_openscad``（只读 --version）。"""
    try:
        from ais.engines.openscad_adapter import probe_openscad

        cap = probe_openscad()
        return {
            "available": bool(cap.available),
            "version": cap.version,
            "reasons": list(cap.reasons or []),
            "executable_name": os.path.basename(cap.executable) if cap.executable else None,
        }
    except Exception:  # noqa: BLE001
        return {"available": False, "version": None, "reasons": ["openscad_probe_failed"], "executable_name": None}


def probe_ffmpeg(
    *,
    which: Callable[[str], str | None] | None = None,
    runner: Callable[[list[str]], Any] | None = None,
) -> dict[str, Any]:
    """只读探测本机 ffmpeg（存在性 + 版本 + 是否带 libx264 编码器）；绝不调用它生成视频。"""
    which_fn = which if which is not None else shutil.which
    try:
        exe = which_fn("ffmpeg")
    except Exception:  # noqa: BLE001
        exe = None
    if not isinstance(exe, str) or not exe.strip():
        return {"found": False, "version": None, "h264_encoder": None, "reasons": ["ffmpeg_not_found"], "executable_name": None}
    exe = exe.strip()

    def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=False)

    run = runner if runner is not None else _default_runner
    version: str | None = None
    encoders_out = ""
    try:
        res = run([exe, "-hide_banner", "-version"])
        out = (getattr(res, "stdout", "") or "") + "\n" + (getattr(res, "stderr", "") or "")
        rc = getattr(res, "returncode", 0)
        if rc not in (0, None):
            return {
                "found": False,
                "version": None,
                "h264_encoder": None,
                "reasons": ["ffmpeg_probe_failed"],
                "executable_name": os.path.basename(exe),
            }
        m = re.search(r"ffmpeg\s+version\s+(\S+)", out)
        if m:
            version = m.group(1)
        enc = run([exe, "-hide_banner", "-encoders"])
        encoders_out = (getattr(enc, "stdout", "") or "") + "\n" + (getattr(enc, "stderr", "") or "")
    except Exception:  # noqa: BLE001
        return {
            "found": False,
            "version": None,
            "h264_encoder": None,
            "reasons": ["ffmpeg_probe_failed"],
            "executable_name": os.path.basename(exe),
        }
    h264 = "libx264" if "libx264" in encoders_out else ("h264" if re.search(r"\bh264\b", encoders_out) else None)
    reasons: list[str] = []
    if version is None:
        reasons.append("ffmpeg_version_unparseable")
    if h264 is None:
        reasons.append("ffmpeg_h264_encoder_not_found")
    return {
        "found": True,
        "version": version,
        "h264_encoder": h264,
        "reasons": reasons,
        "executable_name": os.path.basename(exe),
    }


def probe_freecad(
    *,
    which: Callable[[str], str | None] | None = None,
    exists_fn: Callable[[str], bool] | None = None,
    version_runner: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """只读探测本机 FreeCAD / FreeCADCmd CLI；未安装 → ``reasons=[\"freecad_not_found\"]``。"""
    which_fn = which if which is not None else shutil.which
    exists = exists_fn if exists_fn is not None else os.path.isfile
    exe: str | None = None
    try:
        for name in ("freecad", "FreeCAD", "freecadcmd", "FreeCADCmd"):
            found = which_fn(name)
            if isinstance(found, str) and found.strip():
                exe = found.strip()
                break
    except Exception:  # noqa: BLE001
        exe = None
    if exe is None:
        for cand in ("/usr/bin/freecadcmd", "/usr/local/bin/FreeCADCmd", "/usr/bin/FreeCADCmd", "/snap/bin/freecad.cmd"):
            try:
                if exists(cand):
                    exe = cand
                    break
            except Exception:  # noqa: BLE001
                continue
    if exe is None:
        return {"available": False, "version": None, "reasons": ["freecad_not_found"], "executable_name": None}

    def _default_runner(path: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10, check=False)

    run = version_runner if version_runner is not None else _default_runner
    try:
        res = run(exe)
        out = (getattr(res, "stdout", "") or "") + "\n" + (getattr(res, "stderr", "") or "")
        rc = getattr(res, "returncode", 0)
    except Exception:  # noqa: BLE001
        return {
            "available": False,
            "version": None,
            "reasons": ["freecad_version_probe_failed"],
            "executable_name": os.path.basename(exe),
        }
    if rc not in (0, None):
        return {
            "available": False,
            "version": None,
            "reasons": ["freecad_version_probe_failed"],
            "executable_name": os.path.basename(exe),
        }
    m = re.search(r"FreeCAD\s+(\d+\.\d+(?:\.\d+)?)", out)
    if not m:
        return {
            "available": False,
            "version": None,
            "reasons": ["freecad_version_unparseable"],
            "executable_name": os.path.basename(exe),
        }
    return {"available": True, "version": m.group(1), "reasons": [], "executable_name": os.path.basename(exe)}


def _probe_optional_module(name: str, attr_candidates: tuple[str, ...], available_fn: Callable[[], bool], reason: str) -> dict[str, Any]:
    """探测可选运行期库；``available_fn`` 可被单测 monkeypatch 以模拟缺失。"""
    info = _module_version(name, attr_candidates)
    if not available_fn():
        info = {"available": False, "version": info.get("version"), "reasons": [reason]}
    return info


def probe_environment() -> dict[str, Any]:
    """汇总所有运行期依赖的真实探测结果（供 capabilities 与导出函数共用）。"""
    pillow = _probe_optional_module("PIL", ("__version__",), _pillow_available, "pillow_unavailable")
    reportlab = _probe_optional_module("reportlab", ("Version", "__version__"), _reportlab_available, "reportlab_unavailable")
    numpy = _probe_optional_module("numpy", ("__version__",), _numpy_available, "numpy_unavailable")
    build123d = _module_version("build123d", ("__version__",))
    trimesh = _module_version("trimesh", ("__version__",))
    pypdf = _probe_optional_module("pypdf", ("__version__",), _pypdf_available, "pypdf_unavailable")
    return {
        "python": sys.version.split()[0],
        "pillow": pillow,
        "reportlab": reportlab,
        "numpy": numpy,
        "build123d": build123d,
        "trimesh": trimesh,
        "pypdf": pypdf,
        "blender": _blender_probe(),
        "ffmpeg": probe_ffmpeg(),
        "openscad": _openscad_probe(),
        "freecad": probe_freecad(),
    }


# =========================================================================== #
# 独立回读校验器（不依赖导出路径的实现细节）
# =========================================================================== #
def verify_svg_bytes(raw: bytes) -> dict[str, Any]:
    """独立 XML 回读校验：根节点 / viewBox / 宽高 / 文本（尺寸标注）非空 / 路径非空。"""
    import xml.etree.ElementTree as ET

    out: dict[str, Any] = {"ok": False, "issues": []}
    try:
        text = raw.decode("utf-8")
        root = ET.fromstring(text)
    except Exception as exc:  # noqa: BLE001
        out["issues"].append(f"xml_parse_failed:{type(exc).__name__}")
        return out
    tag = root.tag
    local = tag.rsplit("}", 1)[-1] if "}" in tag else tag
    out["root_tag"] = tag
    out["root_is_svg"] = local == "svg"
    if not out["root_is_svg"]:
        out["issues"].append("root_not_svg")

    viewbox = root.attrib.get("viewBox", "")
    nums: list[float] = []
    try:
        nums = [float(x) for x in viewbox.replace(",", " ").split()]
    except ValueError:
        nums = []
    out["viewbox"] = viewbox
    out["viewbox_valid"] = len(nums) == 4 and nums[2] > 0 and nums[3] > 0
    if not out["viewbox_valid"]:
        out["issues"].append("viewbox_invalid")

    width_attr = root.attrib.get("width", "")
    height_attr = root.attrib.get("height", "")
    out["width_attr"] = width_attr
    out["height_attr"] = height_attr
    wm = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(?:mm)?\s*$", width_attr)
    hm = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(?:mm)?\s*$", height_attr)
    out["width_mm"] = float(wm.group(1)) if wm else None
    out["height_mm"] = float(hm.group(1)) if hm else None
    out["has_positive_size"] = bool(out["width_mm"] and out["height_mm"] and out["width_mm"] > 0 and out["height_mm"] > 0)
    if not out["has_positive_size"]:
        out["issues"].append("width_height_invalid")

    texts: list[str] = []
    path_count = 0
    line_count = 0
    for el in root.iter():
        lt = el.tag.rsplit("}", 1)[-1] if "}" in el.tag else el.tag
        if lt == "text" and (el.text or "").strip():
            texts.append(el.text.strip())
        elif lt == "path":
            path_count += 1
        elif lt == "line":
            line_count += 1
    out["text_count"] = len(texts)
    out["texts_sample"] = texts[:24]
    out["path_count"] = path_count
    out["line_count"] = line_count
    out["has_text"] = len(texts) > 0
    out["has_geometry"] = (path_count + line_count) > 0
    if not out["has_text"]:
        out["issues"].append("no_text_elements")
    if not out["has_geometry"]:
        out["issues"].append("no_geometry_elements")
    out["ok"] = not out["issues"]
    return out


def verify_png_bytes(raw: bytes, *, expected_size: tuple[int, int] | None = None) -> dict[str, Any]:
    """独立 PNG 回读：魔数 + IHDR + Pillow 解码 + 像素方差 / 唯一颜色数。"""
    out: dict[str, Any] = {"ok": False, "issues": []}
    out["magic_ok"] = raw[:8] == PNG_MAGIC
    if not out["magic_ok"]:
        out["issues"].append("bad_png_magic")
        return out
    if len(raw) < 33:
        out["issues"].append("png_too_short")
        return out
    length, ctype = struct.unpack(">I4s", raw[8:16])
    out["first_chunk"] = ctype.decode("ascii", "replace")
    if ctype != b"IHDR" or length != 13:
        out["issues"].append("missing_ihdr")
        return out
    w, h, bit_depth, color_type, _comp, _filt, _inter = struct.unpack(">IIBBBBB", raw[16:29])
    out["ihdr_width"] = w
    out["ihdr_height"] = h
    out["bit_depth"] = bit_depth
    out["color_type"] = color_type
    out["ihdr_ok"] = w > 0 and h > 0 and bit_depth == 8 and color_type == 2
    if not out["ihdr_ok"]:
        out["issues"].append("ihdr_unexpected")
    if expected_size is not None and (w, h) != tuple(expected_size):
        out["issues"].append("size_mismatch")

    if not _pillow_available():
        out["issues"].append("pillow_unavailable_for_readback")
        return out
    import numpy as np
    from PIL import Image

    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
    except Exception as exc:  # noqa: BLE001
        out["issues"].append(f"pillow_decode_failed:{type(exc).__name__}")
        return out
    out["pillow_format"] = im.format
    out["pillow_mode"] = im.mode
    out["pillow_size"] = list(im.size)
    arr = np.asarray(im.convert("RGB"), dtype=np.uint8)
    lum = arr.astype(np.float64) @ np.array([0.299, 0.587, 0.114])
    out["pixel_luminance_std"] = round(float(lum.std()), 4)
    out["pixel_luminance_variance"] = round(float(lum.var()), 4)
    packed = arr[:, :, 0].astype(np.uint32) << 16 | arr[:, :, 1].astype(np.uint32) << 8 | arr[:, :, 2].astype(np.uint32)
    out["unique_colors"] = int(np.unique(packed).size)
    out["not_single_color"] = out["unique_colors"] >= 2 and out["pixel_luminance_variance"] > 1.0
    if im.format != "PNG":
        out["issues"].append("format_not_png")
    if im.mode != "RGB":
        out["issues"].append("mode_not_rgb")
    if not out["not_single_color"]:
        out["issues"].append("image_looks_single_color")
    out["ok"] = not out["issues"]
    return out


def verify_jpg_bytes(raw: bytes, *, expected_size: tuple[int, int] | None = None) -> dict[str, Any]:
    """独立 JPEG 回读：SOI 魔数 + Pillow 解码（RGB）+ 像素方差。"""
    out: dict[str, Any] = {"ok": False, "issues": []}
    out["magic_ok"] = raw[:3] == JPEG_MAGIC and raw[-2:] == b"\xff\xd9"
    if not out["magic_ok"]:
        out["issues"].append("bad_jpeg_magic")
        return out
    if not _pillow_available():
        out["issues"].append("pillow_unavailable_for_readback")
        return out
    import numpy as np
    from PIL import Image

    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
    except Exception as exc:  # noqa: BLE001
        out["issues"].append(f"pillow_decode_failed:{type(exc).__name__}")
        return out
    out["pillow_format"] = im.format
    out["pillow_mode"] = im.mode
    out["pillow_size"] = list(im.size)
    if im.format != "JPEG":
        out["issues"].append("format_not_jpeg")
    if im.mode != "RGB":
        out["issues"].append("mode_not_rgb")
    if expected_size is not None and tuple(im.size) != tuple(expected_size):
        out["issues"].append("size_mismatch")
    arr = np.asarray(im.convert("RGB"), dtype=np.uint8)
    lum = arr.astype(np.float64) @ np.array([0.299, 0.587, 0.114])
    out["pixel_luminance_std"] = round(float(lum.std()), 4)
    out["pixel_luminance_variance"] = round(float(lum.var()), 4)
    packed = arr[:, :, 0].astype(np.uint32) << 16 | arr[:, :, 1].astype(np.uint32) << 8 | arr[:, :, 2].astype(np.uint32)
    out["unique_colors"] = int(np.unique(packed).size)
    out["not_single_color"] = out["unique_colors"] >= 2 and out["pixel_luminance_variance"] > 1.0
    if not out["not_single_color"]:
        out["issues"].append("image_looks_single_color")
    out["ok"] = not out["issues"]
    return out


def verify_pdf_bytes(raw: bytes, *, expected_text: list[str] | None = None) -> dict[str, Any]:
    """独立 PDF 回读：``%PDF-`` / ``%%EOF`` / 页数 / MediaBox / 可提取文本（pypdf 或结构回退）。"""
    out: dict[str, Any] = {"ok": False, "issues": []}
    out["magic_ok"] = raw[:5] == PDF_MAGIC
    if not out["magic_ok"]:
        out["issues"].append("bad_pdf_magic")
        return out
    tail = raw[-2048:]
    out["eof_marker_ok"] = b"%%EOF" in tail
    if not out["eof_marker_ok"]:
        out["issues"].append("missing_eof_marker")
    out["has_image_xobject"] = bool(re.search(rb"/Subtype\s*/Image", raw))
    out["has_text_operator"] = bool(re.search(rb"\bTj\b", raw)) or bool(re.search(rb"\bTJ\b", raw))
    if not out["has_image_xobject"]:
        out["issues"].append("no_embedded_image")

    if _pypdf_available():
        try:
            import pypdf

            reader = pypdf.PdfReader(io.BytesIO(raw))
            out["pages"] = len(reader.pages)
            box = reader.pages[0].mediabox
            out["page_size_pt"] = [round(float(box.width), 2), round(float(box.height), 2)]
            text = "\n".join((p.extract_text() or "") for p in reader.pages)
            out["text_extraction"] = "pypdf"
            out["text_char_count"] = len(text)
            out["text_sample"] = text.strip().replace("\r", "")[:240]
            out["has_extractable_text"] = bool(text.strip())
            if expected_text:
                out["expected_text_found"] = all(tok in text for tok in expected_text)
                if not out["expected_text_found"]:
                    out["issues"].append("expected_text_missing")
        except Exception as exc:  # noqa: BLE001
            out["issues"].append(f"pypdf_read_failed:{type(exc).__name__}")
            out["text_extraction"] = "pypdf_failed"
    else:
        page_objs = re.findall(rb"/Type\s*/Page\b", raw)
        out["pages"] = len(page_objs)
        mb = re.search(rb"/MediaBox\s*\[\s*([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)\s*\]", raw)
        out["page_size_pt"] = [float(mb.group(3)) - float(mb.group(1)), float(mb.group(4)) - float(mb.group(2))] if mb else None
        out["text_extraction"] = "structural_only"
        out["has_extractable_text"] = out["has_text_operator"]
        out["text_char_count"] = None
        out["text_sample"] = ""
        if not out["has_text_operator"]:
            out["issues"].append("no_text_operator_found")
    if not out.get("pages"):
        out["issues"].append("no_pages")
    if out["has_text_operator"] or out.get("has_extractable_text"):
        out["has_text"] = True
    else:
        out["has_text"] = False
    out["ok"] = not out["issues"]
    return out


# =========================================================================== #
# 1) SVG
# =========================================================================== #
def export_svg_from_step(
    step_path: str | Path,
    *,
    part_name: str | None = None,
    material: str | None = None,
    material_id: str | None = None,
    scale: float | str = "auto",
    drawing_number: str | None = None,
    projection: str = "third",
    include_iso: bool = True,
    date: str | None = None,
    page: str = "A3",
    stem: str = "part",
) -> D3ExportResult:
    """从真实 STEP B-rep 导出二维工程图 SVG（复用受保护 ``ais.assembly.drawing_svg``）。"""
    from ais.assembly.drawing_svg import DrawingSvgError, PAGE_SIZES_MM, generate_drawing_svg

    if projection not in ("first", "third"):
        raise D3ExportError("INVALID_PARAMETER", "projection must be 'first' or 'third'")
    if page not in PAGE_SIZES_MM:
        raise D3ExportError("INVALID_PARAMETER", f"page must be one of {sorted(PAGE_SIZES_MM)}")
    p = Path(step_path)
    if not p.is_file():
        raise D3ExportError("FILE_NOT_FOUND", f"STEP file not found: {p.name}")
    try:
        res = generate_drawing_svg(
            p,
            part_name=part_name,
            material=material,
            material_id=material_id,
            scale=scale,
            drawing_number=drawing_number,
            projection=projection,
            include_iso=include_iso,
            date=date,
            page=page,
        )
    except FileNotFoundError:
        raise D3ExportError("FILE_NOT_FOUND", f"STEP file not found: {p.name}") from None
    except DrawingSvgError as exc:
        msg = str(exc)
        code = "INVALID_PARAMETER" if ("projection must be" in msg or "scale must be" in msg or "unsupported page" in msg) else "GEOMETRY_LOAD_FAILED"
        raise D3ExportError(code, msg[:300]) from None

    svg_text = res["svg"]
    raw = svg_text.encode("utf-8")
    rb = verify_svg_bytes(raw)
    if not rb.get("ok"):
        raise D3ExportError("EXPORT_FAILED", "SVG readback verification failed", issues=rb.get("issues", []))
    dims = res.get("dimensions") or []
    dim_values = [d.get("value_text") for d in dims if isinstance(d, dict)]
    rb["dimension_values"] = dim_values
    rb["dimension_labels_present"] = all(str(v) in (rb.get("texts_sample") or res["svg"]) for v in dim_values if v is not None)
    rb["verified_in_env"] = True
    meta: dict[str, Any] = {
        "format": "svg",
        "kind": D3_KINDS["svg"],
        "module": MODULE_NAME,
        "generator": D3_GENERATOR,
        "source": {"format": "step", "basename": p.name, "sha256": _sha256_hex(p.read_bytes())},
        "bytes": len(raw),
        "sha256": _sha256_hex(raw),
        "page": res.get("page"),
        "page_size_mm": res.get("page_size_mm"),
        "scale": res.get("scale"),
        "scale_label": res.get("scale_label"),
        "projection": res.get("projection"),
        "projection_label": res.get("projection_label"),
        "view_projection_method": res.get("view_projection_method"),
        "views": res.get("views"),
        "dimensions": dims,
        "visible_edge_count_total": res.get("visible_edge_count_total"),
        "hidden_edge_count_total": res.get("hidden_edge_count_total"),
        "geometry": {
            **(res.get("geometry") or {}),
            "step_path": None,  # 绝不回显本机路径
        },
        "title_block": res.get("title_block"),
        "readback": rb,
        "verified_in_env": True,
        "honesty_note": SVG_HONESTY_NOTE,
    }
    return D3ExportResult("svg", raw, D3_MEDIA_TYPES["svg"], ".svg", f"{_safe_stem(stem)}.svg", meta)


def _safe_stem(stem: str | None, default: str = "part") -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "_", str(stem or "")).strip("._-")
    return (s or default)[:60]


# =========================================================================== #
# 2) PNG / JPG / PDF —— 共用真实光栅
# =========================================================================== #
def _require_media_backends(need_reportlab: bool = False) -> None:
    missing: list[str] = []
    if not _numpy_available():
        missing.append("numpy_unavailable")
    if not _pillow_available():
        missing.append("pillow_unavailable")
    if need_reportlab and not _reportlab_available():
        missing.append("reportlab_unavailable")
    if missing:
        code = "PDF_BACKEND_UNAVAILABLE" if need_reportlab else "MEDIA_BACKEND_UNAVAILABLE"
        raise D3ExportError(code, "required local rendering/encoding backend is unavailable", reasons=missing)


def _render_source(
    source_path: str | Path,
    *,
    width: int,
    height: int,
    azimuth_deg: Any,
    elevation_deg: Any,
    background: str | None,
    material_color: str | None,
    linear_tolerance_mm: float | None,
    angular_tolerance_rad: float | None,
    supersample: int,
) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    """加载真实几何 → 软件光栅渲染；返回 ``(rgb_array, raster_stats, source_info)``。"""
    p = Path(source_path)
    try:
        cam = validate_camera(width, height, azimuth_deg, elevation_deg, min_dim=MIN_IMAGE_DIM, max_dim=MAX_IMAGE_DIM)
    except RasterError as exc:
        raise D3ExportError("INVALID_PARAMETER", exc.message) from None
    try:
        mesh = load_mesh_arrays(
            p,
            linear_tolerance_mm=linear_tolerance_mm,
            angular_tolerance_rad=angular_tolerance_rad,
            expected_suffixes=MESH_SOURCE_SUFFIXES,
        )
    except ExportFormatError as exc:
        raise _wrap_error(exc) from None
    try:
        rgb, stats = rasterize_mesh(
            mesh.vertices_mm,
            mesh.faces,
            mesh.unit_normals,
            camera=cam,
            background_hex=background or DEFAULT_BACKGROUND_HEX,
            material_hex=material_color or DEFAULT_MATERIAL_HEX,
            supersample=supersample,
        )
    except RasterError as exc:
        raise D3ExportError(exc.code, exc.message) from None

    # 网格有向体积（真实几何量，写入 PDF 元数据；向量化公式避免逐面 Python 循环）
    import numpy as np

    v = mesh.vertices_mm
    f = mesh.faces
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    volume_mm3 = abs(float(np.einsum("ij,ij->i", a, np.cross(b, c)).sum() / 6.0))
    source_info = {
        "format": mesh.source_meta.get("format"),
        "basename": mesh.source_meta.get("basename"),
        "sha256": mesh.source_meta.get("sha256"),
        "bytes": mesh.source_meta.get("bytes"),
        "vertices": mesh.vertex_count,
        "triangles": mesh.face_count,
        "degenerate_dropped": mesh.degenerate_dropped,
        "bbox_mm": [float(x) for x in (mesh.bbox["size"])],
        "volume_mm3": round(volume_mm3, 4),
        "tessellation": mesh.tessellation,
        "unit": "mm",
    }
    return rgb, stats, source_info


def export_png_from_source(
    source_path: str | Path,
    *,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    azimuth_deg: float = DEFAULT_AZIMUTH_DEG,
    elevation_deg: float = DEFAULT_ELEVATION_DEG,
    background: str | None = None,
    material_color: str | None = None,
    linear_tolerance_mm: float | None = None,
    angular_tolerance_rad: float | None = None,
    supersample: int = DEFAULT_SUPERSAMPLE,
    stem: str = "part",
) -> D3ExportResult:
    """真实软件光栅渲染 → 无损 PNG（Pillow 编码 + 独立回读校验）。"""
    _require_media_backends(need_reportlab=False)
    rgb, stats, source_info = _render_source(
        source_path,
        width=width,
        height=height,
        azimuth_deg=azimuth_deg,
        elevation_deg=elevation_deg,
        background=background,
        material_color=material_color,
        linear_tolerance_mm=linear_tolerance_mm,
        angular_tolerance_rad=angular_tolerance_rad,
        supersample=supersample,
    )
    from PIL import Image
    import numpy as np

    buf = io.BytesIO()
    Image.fromarray(rgb, mode="RGB").save(buf, format="PNG", compress_level=6, optimize=False)
    raw = buf.getvalue()
    rb = verify_png_bytes(raw, expected_size=(int(width), int(height)))
    if not rb.get("ok"):
        raise D3ExportError("EXPORT_FAILED", "PNG readback verification failed", issues=rb.get("issues", []))
    # 逐像素回读一致性：解码结果 == 光栅结果
    decoded = np.asarray(Image.open(io.BytesIO(raw)).convert("RGB"), dtype=np.uint8)
    rb["pixel_roundtrip_exact"] = bool(decoded.shape == rgb.shape and (decoded == rgb).all())
    if not rb["pixel_roundtrip_exact"]:
        raise D3ExportError("EXPORT_FAILED", "PNG pixel roundtrip mismatch")
    rb["verified_in_env"] = True
    meta: dict[str, Any] = {
        "format": "png",
        "kind": D3_KINDS["png"],
        "module": MODULE_NAME,
        "generator": D3_GENERATOR,
        "bytes": len(raw),
        "sha256": _sha256_hex(raw),
        "width": int(width),
        "height": int(height),
        "mode": "RGB",
        "lossless": True,
        "source": source_info,
        "raster": stats,
        "bbox_mm": source_info["bbox_mm"],
        "readback": rb,
        "verified_in_env": True,
        "deterministic": True,
        "honesty_note": PNG_HONESTY_NOTE,
    }
    return D3ExportResult("png", raw, D3_MEDIA_TYPES["png"], ".png", f"{_safe_stem(stem)}.png", meta)


def export_jpg_from_source(
    source_path: str | Path,
    *,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    quality: int = DEFAULT_JPEG_QUALITY,
    azimuth_deg: float = DEFAULT_AZIMUTH_DEG,
    elevation_deg: float = DEFAULT_ELEVATION_DEG,
    background: str | None = None,
    material_color: str | None = None,
    linear_tolerance_mm: float | None = None,
    angular_tolerance_rad: float | None = None,
    supersample: int = DEFAULT_SUPERSAMPLE,
    stem: str = "part",
) -> D3ExportResult:
    """真实软件光栅渲染 → JPEG（RGB，明确标明有损压缩与 quality 参数）。"""
    if isinstance(quality, bool) or not isinstance(quality, int):
        raise D3ExportError("INVALID_PARAMETER", "quality must be an integer within [1, 95]")
    if quality < JPEG_QUALITY_MIN or quality > JPEG_QUALITY_MAX:
        raise D3ExportError("INVALID_PARAMETER", f"quality must be within [{JPEG_QUALITY_MIN}, {JPEG_QUALITY_MAX}], got {quality}")
    _require_media_backends(need_reportlab=False)
    rgb, stats, source_info = _render_source(
        source_path,
        width=width,
        height=height,
        azimuth_deg=azimuth_deg,
        elevation_deg=elevation_deg,
        background=background,
        material_color=material_color,
        linear_tolerance_mm=linear_tolerance_mm,
        angular_tolerance_rad=angular_tolerance_rad,
        supersample=supersample,
    )
    from PIL import Image

    buf = io.BytesIO()
    Image.fromarray(rgb, mode="RGB").save(buf, format="JPEG", quality=int(quality), subsampling=2, optimize=False)
    raw = buf.getvalue()
    rb = verify_jpg_bytes(raw, expected_size=(int(width), int(height)))
    if not rb.get("ok"):
        raise D3ExportError("EXPORT_FAILED", "JPEG readback verification failed", issues=rb.get("issues", []))
    rb["verified_in_env"] = True
    meta: dict[str, Any] = {
        "format": "jpg",
        "kind": D3_KINDS["jpg"],
        "module": MODULE_NAME,
        "generator": D3_GENERATOR,
        "bytes": len(raw),
        "sha256": _sha256_hex(raw),
        "width": int(width),
        "height": int(height),
        "mode": "RGB",
        "lossless": False,
        "lossy": True,
        "jpeg_quality": int(quality),
        "subsampling": "4:2:0",
        "lossy_note": JPEG_LOSSY_NOTE.format(q=int(quality)),
        "source": source_info,
        "raster": stats,
        "bbox_mm": source_info["bbox_mm"],
        "readback": rb,
        "verified_in_env": True,
        "deterministic": True,
    }
    return D3ExportResult("jpg", raw, D3_MEDIA_TYPES["jpg"], ".jpg", f"{_safe_stem(stem)}.jpg", meta)


def _pdf_ascii(text: Any, fallback: str = "N/A") -> str:
    """reportlab 内置 Helvetica 只支持 Latin-1：非 ASCII 字符替换为 '?'，绝不写乱码。"""
    s = "" if text is None else str(text)
    out = "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in s).strip()
    return out[:80] if out else fallback


def export_pdf_from_source(
    source_path: str | Path,
    *,
    part_name: str | None = None,
    page: str = "A4",
    width: int = PDF_DEFAULT_WIDTH,
    height: int = PDF_DEFAULT_HEIGHT,
    azimuth_deg: float = DEFAULT_AZIMUTH_DEG,
    elevation_deg: float = DEFAULT_ELEVATION_DEG,
    background: str | None = None,
    material_color: str | None = None,
    linear_tolerance_mm: float | None = None,
    angular_tolerance_rad: float | None = None,
    supersample: int = DEFAULT_SUPERSAMPLE,
    stem: str = "part",
    date_text: str | None = None,
) -> D3ExportResult:
    """reportlab 真 PDF：A4 横向，嵌入真实 PNG 光栅 + 可提取的零件元数据文本。"""
    if page != "A4":
        raise D3ExportError("INVALID_PARAMETER", "pdf export supports page 'A4' (landscape) only")
    _require_media_backends(need_reportlab=True)
    rgb, stats, source_info = _render_source(
        source_path,
        width=width,
        height=height,
        azimuth_deg=azimuth_deg,
        elevation_deg=elevation_deg,
        background=background,
        material_color=material_color,
        linear_tolerance_mm=linear_tolerance_mm,
        angular_tolerance_rad=angular_tolerance_rad,
        supersample=supersample,
    )
    from PIL import Image
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    img_buf = io.BytesIO()
    Image.fromarray(rgb, mode="RGB").save(img_buf, format="PNG", compress_level=6, optimize=False)
    img_png = img_buf.getvalue()

    page_w, page_h = 841.89, 595.28  # A4 landscape (pt)
    pdf_title = "AI Design Studio - D3 Export Report"
    part_line = _pdf_ascii(part_name, fallback=_safe_stem(stem, "part").upper())
    bbox = source_info["bbox_mm"]
    bbox_text = " x ".join(f"{v:g}" for v in bbox)
    lines = [
        f"Part: {part_line}",
        f"Source: {str(source_info.get('format') or 'mesh').upper()} | triangles: {source_info['triangles']} | vertices: {source_info['vertices']}",
        f"Bounding box (mm): {bbox_text}",
        f"Mesh volume (mm^3): {source_info['volume_mm3']:g}",
        "Renderer: orthographic z-buffer software raster + Lambert/Blinn-Phong",
        f"Camera: azimuth {stats['azimuth_deg']:g} deg, elevation {stats['elevation_deg']:g} deg",
        f"Material color: {stats['material_color']} | background: {stats['background']}",
        f"Embedded image: {stats['width']} x {stats['height']} px PNG (real raster render)",
        "Units: millimeters (mm); CAD right-handed Z-up",
        f"Date: {_pdf_ascii(date_text, fallback='2027-01-01')}",
        "Document: verifiable text + embedded raster image; not a placeholder.",
    ]
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(page_w, page_h), invariant=1, pageCompression=0)
    c.setTitle(pdf_title)
    c.setAuthor("AI Design Studio")
    c.setSubject("D3 export report: real software-raster render + part metadata")
    c.setCreator(D3_GENERATOR)

    # 顶端标题条
    c.setFillColorRGB(0.10, 0.14, 0.20)
    c.rect(0, page_h - 46, page_w, 46, stroke=0, fill=1)
    c.setFillColorRGB(1, 1, 1)
    c.setFont("Helvetica-Bold", 16)
    c.drawString(24, page_h - 30, pdf_title)
    c.setFont("Helvetica", 9)
    c.drawRightString(page_w - 24, page_h - 30, f"generator: {D3_GENERATOR}")

    # 左侧嵌入真实 PNG 光栅
    img_x, img_y, img_w, img_h = 24.0, 60.0, 470.0, 470.0 * height / width
    if img_h > page_h - 120:
        img_h = page_h - 120
        img_w = img_h * width / height
        img_x = 24.0 + (470.0 - img_w) / 2.0
    c.setStrokeColorRGB(0.72, 0.76, 0.82)
    c.setLineWidth(0.8)
    c.rect(img_x - 2, img_y - 2, img_w + 4, img_h + 4, stroke=1, fill=0)
    c.drawImage(ImageReader(io.BytesIO(img_png)), img_x, img_y, width=img_w, height=img_h, preserveAspectRatio=True)

    # 右侧元数据列（真实可提取文本）
    tx = 520.0
    ty = page_h - 76
    c.setFillColorRGB(0.10, 0.14, 0.20)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(tx, ty, "Part metadata")
    ty -= 16
    c.setFont("Helvetica", 8.6)
    for line in lines:
        c.drawString(tx, ty, line)
        ty -= 13.5
        if ty < 64:
            break

    # 底部页脚（Helvetica 仅支持 ASCII：绝不把中文写进 PDF 文本导致黑块）
    c.setFillColorRGB(0.35, 0.39, 0.45)
    c.setFont("Helvetica", 7.5)
    c.drawString(
        24,
        28,
        "Honesty: PDF text is extractable; the embedded image is a genuine software-raster render of the STEP geometry, not a placeholder.",
    )
    c.drawRightString(page_w - 24, 28, "Page 1 of 1")
    c.showPage()
    c.save()
    raw = buf.getvalue()

    rb = verify_pdf_bytes(raw, expected_text=["AI Design Studio", part_line])
    if not rb.get("ok"):
        raise D3ExportError("EXPORT_FAILED", "PDF readback verification failed", issues=rb.get("issues", []))
    rb["verified_in_env"] = True
    meta: dict[str, Any] = {
        "format": "pdf",
        "kind": D3_KINDS["pdf"],
        "module": MODULE_NAME,
        "generator": D3_GENERATOR,
        "bytes": len(raw),
        "sha256": _sha256_hex(raw),
        "page": "A4",
        "page_size_pt": [round(page_w, 2), round(page_h, 2)],
        "pages": int(rb.get("pages") or 1),
        "width": int(width),
        "height": int(height),
        "embedded_image": {"format": "png", "bytes": len(img_png), "sha256": _sha256_hex(img_png), "width": int(width), "height": int(height)},
        "title": pdf_title,
        "part_name": part_line,
        "text_lines": lines,
        "source": source_info,
        "raster": stats,
        "bbox_mm": bbox,
        "readback": rb,
        "verified_in_env": True,
        "deterministic": True,
        "honesty_note": PDF_HONESTY_NOTE,
    }
    return D3ExportResult("pdf", raw, D3_MEDIA_TYPES["pdf"], ".pdf", f"{_safe_stem(stem)}.pdf", meta)


# =========================================================================== #
# 3) MP4 / .blend / .FCStd —— 诚实状态（绝不产出占位文件）
# =========================================================================== #
def probe_mp4() -> dict[str, Any]:
    """MP4 能力诚实探测：本机渲染器（Blender）+ 编码器（ffmpeg）实测结果。"""
    blender = _blender_probe()
    ffmpeg = probe_ffmpeg()
    reasons: list[str] = ["mp4_render_pipeline_not_implemented"]
    if not blender.get("available"):
        reasons.extend(blender.get("reasons") or ["blender_not_found"])
    if not ffmpeg.get("found"):
        reasons.extend(ffmpeg.get("reasons") or ["ffmpeg_not_found"])
    elif not ffmpeg.get("h264_encoder"):
        reasons.append("ffmpeg_h264_encoder_not_found")
    return {
        "available": False,
        "reasons": reasons,
        "reason": reasons[0],
        "probe": {"blender": blender, "ffmpeg": ffmpeg},
        "note": MP4_HONESTY_NOTE,
    }


def probe_blend() -> dict[str, Any]:
    blender = _blender_probe()
    if not blender.get("available"):
        return {
            "available": False,
            "reasons": list(blender.get("reasons") or ["blender_not_found"]),
            "reason": (list(blender.get("reasons") or ["blender_not_found"]))[0],
            "probe": {"blender": blender},
            "note": "Blender 未安装（blender_not_found）：不产出假 .blend 二进制；可用 blender_py 离线工程包。",
        }
    return {
        "available": False,
        "reasons": ["blend_binary_not_implemented_use_blender_py_bundle"],
        "reason": "blend_binary_not_implemented_use_blender_py_bundle",
        "probe": {"blender": blender},
        "note": ".blend 二进制需要真实执行 Blender 保存文件，本模块未实现；可用 blender_py 工程包。",
    }


def probe_fcstd() -> dict[str, Any]:
    freecad = probe_freecad()
    if not freecad.get("available"):
        return {
            "available": False,
            "reasons": list(freecad.get("reasons") or ["freecad_not_found"]),
            "reason": (list(freecad.get("reasons") or ["freecad_not_found"]))[0],
            "probe": {"freecad": freecad},
            "note": "FreeCAD 未安装（freecad_not_found）：不产出假 .FCStd 二进制；可用 fcmacro 参数化宏源码。",
        }
    return {
        "available": False,
        "reasons": ["fcstd_binary_not_implemented_use_fcmacro"],
        "reason": "fcstd_binary_not_implemented_use_fcmacro",
        "probe": {"freecad": freecad},
        "note": ".FCStd 二进制需要真实运行 FreeCAD 保存文档，本模块未实现；可用 fcmacro 参数化宏。",
    }


# =========================================================================== #
# 4) 原生工程文件：OpenSCAD .scad
# =========================================================================== #
def _balanced_delimiters(code: str) -> bool:
    pairs = {")": "(", "]": "[", "}": "{"}
    stack: list[str] = []
    for ch in code:
        if ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack[-1] != pairs[ch]:
                return False
            stack.pop()
    return not stack


def _scad_structure_check(script: str) -> dict[str, Any]:
    from ais.engines.openscad_adapter import strip_scad_comments, validate_scad_script

    stripped = strip_scad_comments(script).strip()
    out: dict[str, Any] = {
        "validator_ok": False,
        "balanced_delimiters": _balanced_delimiters(stripped),
        "has_primitive": ("cube(" in stripped) or ("cylinder(" in stripped),
        "terminated": stripped.endswith(";") or stripped.endswith("}"),
        "non_empty": bool(stripped),
    }
    try:
        validate_scad_script(script)
        out["validator_ok"] = True
    except Exception as exc:  # noqa: BLE001
        out["validator_error"] = type(exc).__name__
    out["ok"] = bool(out["validator_ok"] and out["balanced_delimiters"] and out["has_primitive"] and out["terminated"])
    return out


def verify_scad_with_cli(script: str, *, timeout_s: float = 30.0) -> dict[str, Any]:
    """若本机装有 openscad CLI，则真实编译一次验证；未装则诚实返回 ``cli_verified=false``。"""
    probe = _openscad_probe()
    base: dict[str, Any] = {
        "cli_available": bool(probe.get("available")),
        "cli_version": probe.get("version"),
        "cli_verified": False,
        "reason": None,
    }
    if not probe.get("available"):
        base["reason"] = (probe.get("reasons") or ["openscad_not_found"])[0]
        return base
    exe = shutil.which("openscad")
    if not exe:  # pragma: no cover - probe said available
        base["cli_available"] = False
        base["reason"] = "openscad_not_found"
        return base
    from ais.engines.contract import minimal_subprocess_env

    tmp = Path(tempfile.mkdtemp(prefix="ais-d3-scad-"))
    try:
        scad = tmp / "model.scad"
        out_stl = tmp / "model.stl"
        scad.write_text(script, encoding="utf-8")
        proc = subprocess.run(
            [exe, "-o", str(out_stl), str(scad)],
            cwd=str(tmp),
            env=minimal_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        ok = proc.returncode == 0 and out_stl.is_file() and out_stl.stat().st_size > 0
        base["cli_verified"] = bool(ok)
        base["reason"] = "openscad_compile_ok" if ok else "openscad_compile_failed"
        base["exit_code"] = proc.returncode
        return base
    except Exception as exc:  # noqa: BLE001
        base["reason"] = f"openscad_cli_error:{type(exc).__name__}"
        return base
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def export_scad(
    shape: str,
    params: Mapping[str, Any] | None = None,
    *,
    part_name: str | None = None,
    verify_cli: bool = True,
) -> D3ExportResult:
    """生成经词法白名单校验的 OpenSCAD 参数化 ``.scad`` 源码（单位 mm，纯文本确定性）。"""
    from ais.engines.openscad_adapter import generate_openscad_script, validate_scad_script
    from ais.engines.parametric_shapes import EngineParamError, validate_shape_params

    try:
        norm = validate_shape_params(shape, dict(params or {}))
    except EngineParamError as exc:
        raise D3ExportError("INVALID_PARAMS", exc.message, code_detail=exc.code, issues=exc.issues) from None
    try:
        body = generate_openscad_script(shape, norm)
        validate_scad_script(body)
    except EngineParamError as exc:  # pragma: no cover - guarded by validate_shape_params
        raise D3ExportError("INVALID_PARAMS", exc.message, issues=exc.issues) from None

    safe_name = re.sub(r"[\r\n]+", " ", str(part_name or f"{shape}_part")).strip()[:80]
    header = "\n".join(
        [
            "// AI Design Studio D3 - OpenSCAD parametric source (.scad)",
            "// Units: millimeters (mm); all parameters are validated numeric literals.",
            f"// Part: {safe_name}",
            "// Engine boundary: OpenSCAD is GPL-2.0 and is only ever invoked as an external CLI subprocess; never imported or linked.",
            "// Honesty: syntax checked in-process; CLI compile verification depends on local openscad (see X-AIS-Export-Cli-Verified).",
            "",
        ]
    )
    script = header + body
    validate_scad_script(script)
    structure = _scad_structure_check(script)
    if not structure.get("ok"):
        raise D3ExportError("EXPORT_FAILED", "generated .scad failed structural verification", structure=structure)

    cli = verify_scad_with_cli(script) if verify_cli else {
        "cli_available": bool(_openscad_probe().get("available")),
        "cli_version": _openscad_probe().get("version"),
        "cli_verified": False,
        "reason": "cli_verification_skipped",
    }
    raw = script.encode("utf-8")
    meta: dict[str, Any] = {
        "format": "scad",
        "kind": D3_KINDS["scad"],
        "module": MODULE_NAME,
        "generator": D3_GENERATOR,
        "shape": shape,
        "params": norm,
        "units": "mm",
        "bytes": len(raw),
        "sha256": _sha256_hex(raw),
        "structure": structure,
        "cli_verification": cli,
        "cli_verified": bool(cli.get("cli_verified")),
        "verified_in_env": True,
        "deterministic": True,
        "honesty_note": SCAD_HONESTY_NOTE,
    }
    return D3ExportResult("scad", raw, D3_MEDIA_TYPES["scad"], ".scad", f"{_safe_stem(part_name or shape)}.scad", meta)


# =========================================================================== #
# 5) 原生工程文件：FreeCAD .FCMacro
# =========================================================================== #
_FCMACRO_TEMPLATE = '''# -*- coding: utf-8 -*-
# AI Design Studio D3 - FreeCAD parametric macro (.FCMacro)
# Units: millimeters (mm); all parameters are validated numeric literals.
# Part: @@PART@@
# Generator: @@GENERATOR@@
# Honesty: generated offline and syntax-checked with Python ast.parse; FreeCAD was NOT
# run on the generating host (cli_verified=false unless the host reports FreeCAD available).
# Usage: FreeCAD -> Macro -> Macros... -> Execute, or: FreeCADCmd this_file.FCMacro
import FreeCAD as App
import Part

SHAPE = @@SHAPE@@
PARAMS = @@PARAMS@@


def _box_centered(length, width, height):
    return Part.makeBox(
        length,
        width,
        height,
        App.Vector(-length / 2.0, -width / 2.0, -height / 2.0),
    )


def build_shape():
    if SHAPE == "box":
        return _box_centered(PARAMS["length"], PARAMS["width"], PARAMS["height"])
    if SHAPE == "cylinder":
        radius = float(PARAMS["radius"])
        height = float(PARAMS["height"])
        return Part.makeCylinder(radius, height, App.Vector(0.0, 0.0, -height / 2.0))
    if SHAPE == "mounting_plate":
        length = float(PARAMS["plate_length"])
        width = float(PARAMS["plate_width"])
        thickness = float(PARAMS["thickness"])
        hole_d = float(PARAMS["hole_diameter"])
        margin = float(PARAMS["margin"])
        plate = _box_centered(length, width, thickness)
        for sx in (-1.0, 1.0):
            for sy in (-1.0, 1.0):
                cx = sx * (length / 2.0 - margin)
                cy = sy * (width / 2.0 - margin)
                cutter = Part.makeCylinder(
                    hole_d / 2.0,
                    thickness + 2.0,
                    App.Vector(cx, cy, -(thickness + 2.0) / 2.0),
                )
                plate = plate.cut(cutter)
        return plate
    raise ValueError("unsupported shape: " + str(SHAPE))


def build_document(doc_name="AIS_Part"):
    doc = App.newDocument(doc_name)
    obj = doc.addObject("Part::Feature", "AIS_Part")
    obj.Shape = build_shape()
    doc.recompute()
    return doc


if __name__ == "__main__":
    build_document()
'''


def export_fcmacro(
    shape: str,
    params: Mapping[str, Any] | None = None,
    *,
    part_name: str | None = None,
) -> D3ExportResult:
    """生成确定性、可 ``ast.parse`` 的 FreeCAD 参数化宏源码（``.FCMacro``）。"""
    from ais.engines.parametric_shapes import EngineParamError, validate_shape_params

    try:
        norm = validate_shape_params(shape, dict(params or {}))
    except EngineParamError as exc:
        raise D3ExportError("INVALID_PARAMS", exc.message, code_detail=exc.code, issues=exc.issues) from None
    safe_name = re.sub(r"[\r\n]+", " ", str(part_name or f"{shape}_part")).strip()[:80]
    script = _FCMACRO_TEMPLATE
    script = script.replace("@@PART@@", safe_name)
    script = script.replace("@@GENERATOR@@", D3_GENERATOR)
    script = script.replace("@@SHAPE@@", json.dumps(shape))
    script = script.replace("@@PARAMS@@", json.dumps({k: norm[k] for k in sorted(norm)}, ensure_ascii=True))
    try:
        tree = ast.parse(script)
    except SyntaxError as exc:  # pragma: no cover - template is fixed
        raise D3ExportError("EXPORT_FAILED", f"generated .FCMacro failed ast.parse: {exc.msg}") from None
    funcs = sorted(n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef))
    imported = sorted(
        alias.name for n in ast.walk(tree) if isinstance(n, ast.Import) for alias in n.names
    )
    structure = {
        "ast_parse_ok": True,
        "function_count": len(funcs),
        "functions": funcs,
        "imports": imported,
        "has_freecad_import": "FreeCAD" in imported,
        "has_part_import": "Part" in imported,
        "has_document_builder": "build_document" in funcs and "build_shape" in funcs,
        "has_params_literal": "PARAMS = " in script,
        "ok": ("FreeCAD" in imported and "Part" in imported and "build_document" in funcs and "build_shape" in funcs),
    }
    if not structure["ok"]:  # pragma: no cover - defensive
        raise D3ExportError("EXPORT_FAILED", "generated .FCMacro failed structural verification", structure=structure)

    fc = probe_freecad()
    cli = {
        "cli_available": bool(fc.get("available")),
        "cli_version": fc.get("version"),
        "cli_verified": False,
        "reason": "freecad_macro_exec_not_auto_verified" if fc.get("available") else (fc.get("reasons") or ["freecad_not_found"])[0],
    }
    raw = script.encode("utf-8")
    meta: dict[str, Any] = {
        "format": "fcmacro",
        "kind": D3_KINDS["fcmacro"],
        "module": MODULE_NAME,
        "generator": D3_GENERATOR,
        "shape": shape,
        "params": norm,
        "units": "mm",
        "bytes": len(raw),
        "sha256": _sha256_hex(raw),
        "structure": structure,
        "cli_verification": cli,
        "cli_verified": False,
        "verified_in_env": True,
        "deterministic": True,
        "honesty_note": FCMACRO_HONESTY_NOTE,
    }
    return D3ExportResult("fcmacro", raw, D3_MEDIA_TYPES["fcmacro"], ".FCMacro", f"{_safe_stem(part_name or shape)}.FCMacro", meta)


# =========================================================================== #
# 6) 原生工程文件：Blender .py 工程包（dry-run，可 ast.parse）
# =========================================================================== #
def export_blender_py_bundle(
    source_path: str | Path,
    *,
    material: str = "aluminum_6061",
    mode: str = "preview",
    resolution_x: int = 1280,
    resolution_y: int = 720,
    samples: int = 32,
    linear_tolerance_mm: float | None = None,
    angular_tolerance_rad: float | None = None,
    stem: str = "part",
) -> D3ExportResult:
    """从真实 STEP/STL 导出确定性 Blender 工程包（render_scene.py + manifest + README + 真实 GLB）。"""
    from ais.export.glb import GlbExportError, export_glb_from_step, export_glb_from_stl
    from ais.render.blender_export import (
        BUNDLE_MANIFEST_VERSION,
        ZIP_README_NAME,
        ZIP_SCRIPT_NAME,
        export_blender_bundle_bytes,
        scan_text_for_leaks,
    )
    from ais.render.errors import RenderError
    from ais.render.scene import make_studio_scene, validate_asset_filename
    from ais.export.geometry_io import STEP_SUFFIXES, STL_SUFFIXES

    p = Path(source_path)
    if not p.is_file():
        raise D3ExportError("FILE_NOT_FOUND", f"source file not found: {p.name}")
    suffix = p.suffix.lower()
    if suffix in STEP_SUFFIXES:
        try:
            glb_kwargs: dict[str, Any] = {"name": _safe_stem(stem), "material": material}
            if linear_tolerance_mm is not None:
                glb_kwargs["linear_tolerance_mm"] = linear_tolerance_mm
            if angular_tolerance_rad is not None:
                glb_kwargs["angular_tolerance_rad"] = angular_tolerance_rad
            glb_res = export_glb_from_step(p, **glb_kwargs)
        except GlbExportError as exc:
            raise _wrap_error(exc) from None
        src_kind = "step"
    elif suffix in STL_SUFFIXES:
        try:
            glb_res = export_glb_from_stl(p, name=_safe_stem(stem), material=material)
        except GlbExportError as exc:
            raise _wrap_error(exc) from None
        src_kind = "stl"
    else:
        raise D3ExportError("UNSUPPORTED_FORMAT", "blender_py requires a .step/.stp or .stl source")

    asset_name = validate_asset_filename(f"{_safe_stem(stem)}.glb")
    if isinstance(samples, bool) or not isinstance(samples, int) or not (1 <= samples <= 4096):
        raise D3ExportError("INVALID_PARAMETER", "samples must be an integer within [1, 4096]")
    for label, val in (("resolution_x", resolution_x), ("resolution_y", resolution_y)):
        if isinstance(val, bool) or not isinstance(val, int) or not (64 <= val <= 4096):
            raise D3ExportError("INVALID_PARAMETER", f"{label} must be an integer within [64, 4096]")
    if mode not in ("preview", "render"):
        raise D3ExportError("INVALID_PARAMETER", "mode must be 'preview' or 'render'")

    try:
        scene = make_studio_scene(
            source_file=asset_name,
            material=material,
            resolution_x=int(resolution_x),
            resolution_y=int(resolution_y),
            samples=int(samples),
            output_format="PNG",
            output_basename=_safe_stem(stem) + "_studio",
        )
        bundle = export_blender_bundle_bytes(scene, asset_files={asset_name: glb_res.glb}, mode=mode)
    except RenderError as exc:
        raise D3ExportError(exc.code, exc.message, **exc.details) from None

    # 独立回读校验：zip 条目 / ast.parse / manifest 诚实标志 / 无本机路径或密钥 / 资产字节一致
    try:
        zf = zipfile.ZipFile(io.BytesIO(bundle))
    except zipfile.BadZipFile:
        raise D3ExportError("EXPORT_FAILED", "generated Blender bundle is not a valid zip") from None
    names = sorted(zf.namelist())
    script_bytes = zf.read(ZIP_SCRIPT_NAME)
    script_text = script_bytes.decode("utf-8")
    readme_text = zf.read(ZIP_README_NAME).decode("utf-8")
    manifest_text = zf.read("scene_manifest.json").decode("utf-8")
    manifest = json.loads(manifest_text)
    try:
        ast.parse(script_text)
        ast_parse_ok = True
    except SyntaxError:  # pragma: no cover - template fixed upstream
        ast_parse_ok = False
    leaks: list[str] = []
    for text in (script_text, readme_text, manifest_text):
        leaks.extend(scan_text_for_leaks(text))
    asset_entry = f"assets/{asset_name}"
    asset_ok = asset_entry in names and zf.read(asset_entry) == glb_res.glb
    checks = {
        "ast_parse_ok": ast_parse_ok,
        "entries_ok": all(n in names for n in (ZIP_SCRIPT_NAME, ZIP_README_NAME, "scene_manifest.json", asset_entry)),
        "manifest_ok": (
            manifest.get("manifest_version") == BUNDLE_MANIFEST_VERSION
            and manifest.get("dry_run") is True
            and manifest.get("executed") is False
            and manifest.get("has_rendered_output") is False
            and manifest.get("mode") == mode
        ),
        "asset_roundtrip_ok": asset_ok,
        "leak_scan_clean": not leaks,
        "has_bpy": "import bpy" in script_text,
    }
    if leaks:
        raise D3ExportError("UNSAFE_BUNDLE_CONTENT", "generated Blender bundle failed leak scan", issues=sorted(set(leaks)))
    if not all(checks.values()):
        raise D3ExportError("EXPORT_FAILED", "generated Blender bundle failed readback verification", checks=checks)

    blender = _blender_probe()
    cli = {
        "cli_available": bool(blender.get("available")),
        "cli_version": blender.get("version"),
        "cli_verified": False,
        "reason": "blender_not_run_offline_dry_run" if blender.get("available") else (blender.get("reasons") or ["blender_not_found"])[0],
    }
    raw = bundle
    meta: dict[str, Any] = {
        "format": "blender_py",
        "kind": D3_KINDS["blender_py"],
        "module": MODULE_NAME,
        "generator": D3_GENERATOR,
        "bytes": len(raw),
        "sha256": _sha256_hex(raw),
        "source": {"format": src_kind, "basename": p.name, "glb_bytes": len(glb_res.glb), "glb_sha256": _sha256_hex(glb_res.glb)},
        "bundle": {
            "entries": names,
            "script_name": ZIP_SCRIPT_NAME,
            "script_bytes": len(script_bytes),
            "script_sha256": _sha256_hex(script_bytes),
            "manifest_version": BUNDLE_MANIFEST_VERSION,
            "mode": mode,
            "dry_run": True,
            "executed": False,
            "has_rendered_output": False,
            "asset": {"entry": asset_entry, "bytes": len(glb_res.glb), "sha256": _sha256_hex(glb_res.glb)},
        },
        "checks": checks,
        "cli_verification": cli,
        "cli_verified": False,
        "verified_in_env": True,
        "deterministic": True,
        "honesty_note": BLENDER_PY_HONESTY_NOTE,
    }
    return D3ExportResult("blender_py", raw, D3_MEDIA_TYPES["blender_py"], ".zip", f"{_safe_stem(stem)}_blender.zip", meta)


# =========================================================================== #
# 7) 能力探测文档：GET /api/v2/export-d3/capabilities
# =========================================================================== #
def _cap_entry(
    fmt: str,
    *,
    available: bool,
    reasons: list[str],
    verified_in_env: bool,
    limits: list[str],
    note: str,
    cli_verified: bool | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "format": fmt,
        "available": bool(available),
        "status": "available" if available else "unavailable",
        "kind": D3_KINDS[fmt],
        "media_type": D3_MEDIA_TYPES[fmt],
        "extensions": list(D3_EXTENSIONS[fmt]),
        "endpoint": D3_ENDPOINTS[fmt],
        "reason": (reasons[0] if reasons else None),
        "reasons": list(reasons),
        "verified_in_env": bool(verified_in_env),
        "cli_verified": cli_verified,
        "limits": list(limits),
        "note": note,
    }
    if extra:
        entry.update(extra)
    return entry


def probe_capabilities(environment: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """如实列出 10 种格式的 available / kind / reason / verified_in_env（纯函数，可注入环境）。"""
    env = dict(environment) if environment is not None else probe_environment()

    def _ok(name: str) -> bool:
        return bool((env.get(name) or {}).get("available"))

    pillow = _ok("pillow")
    reportlab = _ok("reportlab")
    numpy = _ok("numpy")
    build123d = _ok("build123d")
    trimesh = _ok("trimesh")
    blender = dict(env.get("blender") or {"available": False, "reasons": ["blender_not_found"]})
    ffmpeg = dict(env.get("ffmpeg") or {"found": False, "reasons": ["ffmpeg_not_found"]})
    openscad = dict(env.get("openscad") or {"available": False, "reasons": ["openscad_not_found"]})
    freecad = dict(env.get("freecad") or {"available": False, "reasons": ["freecad_not_found"]})

    # SVG：STEP B-rep 投影
    svg_reasons = [] if build123d else ["build123d_unavailable"]
    # PNG/JPG：numpy 光栅 + Pillow 编码 + (build123d 或 trimesh) 读几何
    raster_reasons: list[str] = []
    if not numpy:
        raster_reasons.append("numpy_unavailable")
    if not pillow:
        raster_reasons.append("pillow_unavailable")
    if not (build123d or trimesh):
        raster_reasons.append("geometry_loader_unavailable")
    pdf_reasons = list(raster_reasons)
    if not reportlab:
        pdf_reasons.append("reportlab_unavailable")
    # blender_py：GLB 导出（build123d/trimesh）+ 既有 blender_export 脚本生成
    bpy_reasons: list[str] = []
    if not (build123d or trimesh):
        bpy_reasons.append("geometry_loader_unavailable")
    if not numpy:
        bpy_reasons.append("numpy_unavailable")

    # 诚实不可用项（动态探测）
    mp4_reasons = ["mp4_render_pipeline_not_implemented"]
    if not blender.get("available"):
        mp4_reasons.extend(blender.get("reasons") or ["blender_not_found"])
    if not ffmpeg.get("found"):
        mp4_reasons.extend(ffmpeg.get("reasons") or ["ffmpeg_not_found"])
    elif not ffmpeg.get("h264_encoder"):
        mp4_reasons.append("ffmpeg_h264_encoder_not_found")

    blend_reasons = list(blender.get("reasons") or ["blender_not_found"]) if not blender.get("available") else [
        "blend_binary_not_implemented_use_blender_py_bundle"
    ]
    fcstd_reasons = list(freecad.get("reasons") or ["freecad_not_found"]) if not freecad.get("available") else [
        "fcstd_binary_not_implemented_use_fcmacro"
    ]

    entries: dict[str, dict[str, Any]] = {
        "svg": _cap_entry(
            "svg",
            available=not svg_reasons,
            reasons=svg_reasons,
            verified_in_env=not svg_reasons,
            limits=[
                "二维工程图 SVG 复用 ais.assembly.drawing_svg（受保护文件，只读导入）：OCCT HLR 三视图 + 总长/总宽/总高尺寸 + 标题栏",
                "只接受 STEP B-rep 源；STL 网格不能投影工程图（422 UNSUPPORTED_FORMAT）",
                "不写 GD&T/公差/表面粗糙度符号；日期默认取当天（可用 date 参数固定）",
            ],
            note=f"生成后独立 XML 回读校验（根节点 / viewBox / 宽高 / 文本 / 路径）。{SVG_HONESTY_NOTE}",
        ),
        "png": _cap_entry(
            "png",
            available=not raster_reasons,
            reasons=raster_reasons,
            verified_in_env=not raster_reasons,
            limits=[
                "正交投影软件光栅（numpy z-buffer 逐三角面可见性 + Lambert/Blinn-Phong 平面着色），无抗锯齿外的高阶特效",
                f"默认 {DEFAULT_WIDTH}×{DEFAULT_HEIGHT} px，允许 64..{MAX_IMAGE_DIM}；supersample=2 时 2×2 box 降采样",
                "STEP 三角化默认 0.05 mm / 0.15 rad（可调）；STL 直接读网格",
                "纯本地 CPU 渲染，不含地面阴影/环境贴图/景深",
            ],
            note=PNG_HONESTY_NOTE,
        ),
        "jpg": _cap_entry(
            "jpg",
            available=not raster_reasons,
            reasons=raster_reasons,
            verified_in_env=not raster_reasons,
            limits=[
                "与 PNG 同源的真实软件光栅，Pillow JPEG 编码（RGB，quality 1..95 默认 90，4:2:0 色度抽样）",
                "有损压缩：像素不会与 PNG 逐位一致（元数据写明 quality 与 lossy_note）",
            ],
            note="真实 JPEG（魔数 FF D8 FF，Pillow 回读为 RGB），非改扩展名。",
        ),
        "pdf": _cap_entry(
            "pdf",
            available=not pdf_reasons,
            reasons=pdf_reasons,
            verified_in_env=not pdf_reasons,
            limits=[
                "reportlab 生成 A4 横向单页（842×595 pt）：标题条 + 真实 PNG 光栅图 + 可提取元数据文本",
                "文本使用内置 Helvetica（仅 ASCII/Latin-1，非 ASCII 零件名以 ? 替代，不嵌入 CJK 字体）",
                "不写多页表格/矢量工程图；矢量工程图请用 SVG",
            ],
            note=PDF_HONESTY_NOTE,
        ),
        "mp4": _cap_entry(
            "mp4",
            available=False,
            reasons=mp4_reasons,
            verified_in_env=False,
            limits=[
                "本模块不产出占位/静音/纯色 .mp4 冒充渲染视频",
                "真实 MP4 需要 Blender（≥4.2）渲染器 + ffmpeg H.264 编码器的真实链路；本机 Blender 未安装",
            ],
            note=MP4_HONESTY_NOTE,
            extra={"probe": {"blender": blender, "ffmpeg": ffmpeg}},
        ),
        "scad": _cap_entry(
            "scad",
            available=True,
            reasons=[],
            verified_in_env=True,
            cli_verified=False if not openscad.get("available") else None,
            limits=[
                "参数化源码（source_script），支持白名单形状 box / cylinder / mounting_plate；参数经 C5 严格数值白名单（拒字符串/注入/越界）",
                "单位 mm；经 validate_scad_script 词法白名单 + 括号闭合检查；OpenSCAD GPL-2.0 只作外部 CLI，不进主进程",
                f"本机 openscad CLI：{'已安装 ' + str(openscad.get('version')) if openscad.get('available') else '未安装（' + str((openscad.get('reasons') or ['openscad_not_found'])[0]) + '）→ cli_verified=false'}",
            ],
            note=SCAD_HONESTY_NOTE,
            extra={"probe": {"openscad": openscad}},
        ),
        "fcstd": _cap_entry(
            "fcstd",
            available=False,
            reasons=fcstd_reasons,
            verified_in_env=False,
            limits=[
                "不产出假 .FCStd 二进制（FreeCAD 文档 zip 结构复杂，需要真实 FreeCAD 保存）",
                "需要参数化源码请用 fcmacro（POST /api/v2/export-d3/fcmacro）",
            ],
            note="诚实不可用：本机无 FreeCAD（freecad_not_found）→ POST 返回 503。",
            extra={"probe": {"freecad": freecad}},
        ),
        "fcmacro": _cap_entry(
            "fcmacro",
            available=True,
            reasons=[],
            verified_in_env=True,
            cli_verified=False,
            limits=[
                "参数化 FreeCAD Part 宏源码（source_script），支持 box / cylinder / mounting_plate，参数经 C5 严格数值白名单",
                "单位 mm；通过 Python ast.parse 与结构校验（import FreeCAD/Part、build_document/build_shape）",
                f"本机 FreeCAD：未安装（{(freecad.get('reasons') or ['freecad_not_found'])[0]}）→ 未在 FreeCAD 中运行验证（cli_verified=false）",
            ],
            note=FCMACRO_HONESTY_NOTE,
            extra={"probe": {"freecad": freecad}},
        ),
        "blend": _cap_entry(
            "blend",
            available=False,
            reasons=blend_reasons,
            verified_in_env=False,
            limits=[
                "不产出假 .blend 二进制；.blend 需要真实 Blender 执行并保存",
                "需要 Blender 工程请用 blender_py（离线工程包：render_scene.py + manifest + README + GLB 资产）",
            ],
            note="诚实不可用：Blender 未安装（blender_not_found）→ POST 返回 503。",
            extra={"probe": {"blender": blender}},
        ),
        "blender_py": _cap_entry(
            "blender_py",
            available=not bpy_reasons,
            reasons=bpy_reasons,
            verified_in_env=not bpy_reasons,
            cli_verified=False,
            limits=[
                "确定性 zip 工程包：render_scene.py（过 ast.parse）+ scene_manifest.json + README_BLENDER.txt + assets/<name>.glb（真实 GLB）",
                "复用 ais.render.blender_export（选项 B 第四棒）；dry_run=true, executed=false, has_rendered_output=false",
                f"本机 Blender：{'已安装 ' + str(blender.get('version')) if blender.get('available') else '未安装（' + str((blender.get('reasons') or ['blender_not_found'])[0]) + '）'} → 未真机执行渲染（cli_verified=false）",
            ],
            note=BLENDER_PY_HONESTY_NOTE,
            extra={"probe": {"blender": blender}},
        ),
    }

    formats = [entries[fmt] for fmt in D3_EXPORT_ORDER]
    available_count = sum(1 for f in formats if f["available"])
    return {
        "ok": True,
        "module": MODULE_NAME,
        "generator": D3_GENERATOR,
        "count": len(formats),
        "available_count": available_count,
        "unavailable_count": len(formats) - available_count,
        "formats": formats,
        "format_index": {
            f["format"]: {
                k: f[k]
                for k in ("available", "status", "kind", "media_type", "extensions", "endpoint", "reason", "reasons", "verified_in_env", "cli_verified")
            }
            for f in formats
        },
        "environment": env,
        "honesty": (
            "available / reasons / verified_in_env 均为本次请求实时探测（只读 import 与 CLI --version / -encoders 检查，"
            "不写用户文件、不外呼）；unavailable 的格式绝不产出占位文件，也绝不以其它格式冒充。"
            "verified_in_env=true 表示本环境已实际导出并经独立回读/解析校验；source_script 的 cli_verified=false "
            "表示目标应用（OpenSCAD / FreeCAD / Blender）本机未安装，未做真机编译/运行验证。"
        ),
    }


__all__ = [
    "D3_ENDPOINTS",
    "D3_EXPORT_ORDER",
    "D3_EXTENSIONS",
    "D3_GENERATOR",
    "D3_KINDS",
    "D3_MEDIA_TYPES",
    "D3ExportError",
    "D3ExportResult",
    "DEFAULT_HEIGHT",
    "DEFAULT_JPEG_QUALITY",
    "DEFAULT_SUPERSAMPLE",
    "DEFAULT_WIDTH",
    "JPEG_LOSSY_NOTE",
    "MODULE_NAME",
    "PNG_MAGIC",
    "JPEG_MAGIC",
    "PDF_MAGIC",
    "export_fcmacro",
    "export_blender_py_bundle",
    "export_jpg_from_source",
    "export_pdf_from_source",
    "export_png_from_source",
    "export_scad",
    "export_svg_from_step",
    "probe_blend",
    "probe_capabilities",
    "probe_environment",
    "probe_fcstd",
    "probe_ffmpeg",
    "probe_freecad",
    "probe_mp4",
    "verify_jpg_bytes",
    "verify_pdf_bytes",
    "verify_png_bytes",
    "verify_scad_with_cli",
    "verify_svg_bytes",
]
